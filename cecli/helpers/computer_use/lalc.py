"""Look-and-Look-Closer (LALC): low-token decision-model coordinate grounding.

Implements the Experiment 21c pipeline as a standalone, provider-agnostic module:
1. One-time 3-fiducial session probe selects the optimal representation family
   (``choice`` vs. ``distribution``) for the configured decision model.
2. Step 1 ("look") localizes the target on a ruler-margined full screenshot with
   0 fiducials (``choice_10`` or ``distribution``).
3. Step 2 ("look closer") crops a square window directly from the raw image
   (no outer margin), resizes to 800x800 with edge rulers, and refines the
   target center (``choice_20`` with ``Between`` labels or ``distribution``).
4. Confidence-gated multi-guess defaults to 1 guess and retries to a 3-guess
   median only when Step 1 and Step 2 strongly disagree, Step 2 lands near an
   unclamped crop border, or choice top-3 adjacent bin mass is low.
"""

from __future__ import annotations

import asyncio
import base64
import io
import math
import random
import secrets
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from PIL import Image, ImageDraw, ImageFont, ImageStat

from cecli.helpers import decisions

ImageInput = Union[Image.Image, Path, str]

AXIS_EDGES = {
    "x": ("left edge", "right edge"),
    "y": ("top edge", "bottom edge"),
}
BACKGROUND_RGB = (243, 244, 246)
FIDUCIAL_FILL = (250, 204, 21)
FIDUCIAL_OUTLINE = (17, 24, 39)
FIDUCIAL_RADIUS_PX = 14

FULL_STATE_TEXT = (
    "Screenshot of a web app with top (x: 0.0 left to 1.0 right) and left "
    "(y: 0.0 top to 1.0 bottom) rulers. Estimate element-center coordinates "
    "using the ruler ticks."
)
ZOOM_STATE_TEXT = (
    "Zoomed crop of a web app with top (x: 0.0 left to 1.0 right) and left "
    "(y: 0.0 top to 1.0 bottom) rulers. Estimate element-center coordinates "
    "using the ruler ticks."
)


@dataclass(frozen=True)
class LalcConfig:
    """Configuration for Look-and-Look-Closer coordinate grounding."""

    canvas_margin_px: int = 56
    zoom_size: int = 800
    crop_radius_frac: float = 0.20
    probe_fiducials: int = 3
    max_guesses: int = 3
    disagreement_frac: float = 0.22
    edge_margin: float = 0.12
    top3_mass_threshold: float = 0.65
    bin_style: str = "between"
    fiducial_seed: int = 42


@dataclass(frozen=True)
class ProbeResult:
    """Outcome of the one-time 3-fiducial session mode probe."""

    selected_family: str
    rmse_pct: Dict[str, float]
    input_tokens: int
    output_tokens: int
    model: Optional[str] = None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True)
class LocateResult:
    """Predicted target center in raw image pixel coordinates."""

    x: float
    y: float
    step1_xy: Tuple[float, float]
    guesses_executed: int
    gate_triggered: bool
    gate_reasons: List[str] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    mode_family: str = "choice"

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class LookAndLookCloser:
    """Two-step coordinate locator backed by ``cecli.helpers.decisions``."""

    def __init__(
        self,
        client: Optional[decisions.DecisionsClient] = None,
        config: Optional[LalcConfig] = None,
        mode_family: Optional[str] = None,
    ) -> None:
        self.client = client or decisions.DecisionsClient()
        self.config = config or LalcConfig()
        self.mode_family = mode_family
        self.last_probe: Optional[ProbeResult] = None

    async def probe(self, image: ImageInput) -> ProbeResult:
        """Run a one-time 3-fiducial probe to select ``choice`` or ``distribution``."""
        page_image = _load_image(image)
        canvas = _make_canvas(page_image, self.config.canvas_margin_px)
        ticked_canvas = _draw_ruler(canvas)
        fiducials = _select_probe_fiducials(
            page_image,
            self.config.canvas_margin_px,
            ticked_canvas.size,
            count=self.config.probe_fiducials,
            seed=self.config.fiducial_seed,
        )
        probe_image = _draw_fiducials(ticked_canvas, fiducials)
        image_hash = _random_hash()
        labels = ", ".join(f["label"] for f in fiducials)
        state = _image_state(
            probe_image,
            f"{FULL_STATE_TEXT} Yellow circular fiducials labeled {labels}. "
            f"Image Hash: {image_hash}",
            "probe_fiducials.png",
        )

        rmse_pct: Dict[str, float] = {}
        total_in = 0
        total_out = 0
        model_name: Optional[str] = None

        for family, mode in (("choice", "choice_10"), ("distribution", "distribution")):
            questions = {}

            for fiducial in fiducials:
                label = fiducial["label"]

                for axis in ("x", "y"):
                    questions[f"probe_{mode}_{label}_{axis}"] = _coordinate_question(
                        f"fiducial {label}",
                        axis,
                        mode,
                        zoom=False,
                        bin_style=self.config.bin_style,
                        query_hash=image_hash,
                    )

            response = await self.client.evaluate(state, questions)
            model_name = response.model
            inp, out = _extract_usage(response.usage)
            total_in += inp
            total_out += out

            sq_errors = []

            for fiducial in fiducials:
                label = fiducial["label"]
                pred_x, _ = _extract_coord_and_confidence(
                    response,
                    f"probe_{mode}_{label}_x",
                    mode,
                    bin_style=self.config.bin_style,
                )
                pred_y, _ = _extract_coord_and_confidence(
                    response,
                    f"probe_{mode}_{label}_y",
                    mode,
                    bin_style=self.config.bin_style,
                )
                true_x = fiducial["pct"][0] / 100.0
                true_y = fiducial["pct"][1] / 100.0
                sq_errors.append(((pred_x - true_x) * 100.0) ** 2)
                sq_errors.append(((pred_y - true_y) * 100.0) ** 2)

            rmse_pct[family] = round(math.sqrt(sum(sq_errors) / len(sq_errors)), 3)

        selected = min(rmse_pct, key=lambda key: rmse_pct[key])
        result = ProbeResult(
            selected_family=selected,
            rmse_pct=rmse_pct,
            input_tokens=total_in,
            output_tokens=total_out,
            model=model_name,
        )
        self.mode_family = selected
        self.last_probe = result

        return result

    async def locate(
        self,
        image: ImageInput,
        target_description: str,
        *,
        auto_probe: bool = True,
        max_guesses: Optional[int] = None,
    ) -> LocateResult:
        """Locate the center of ``target_description`` in raw image pixel coordinates."""
        page_image = _load_image(image)

        if self.mode_family is None:
            if not auto_probe:
                raise RuntimeError(
                    "mode_family is not set; call probe() first or pass auto_probe=True."
                )

            await self.probe(page_image)

        canvas = _make_canvas(page_image, self.config.canvas_margin_px)
        ticked_canvas = _draw_ruler(canvas)
        full_data_url = _encode_png_data_url(ticked_canvas)

        return await self._locate_with_prepared_full(
            page_image=page_image,
            canvas_size=ticked_canvas.size,
            full_data_url=full_data_url,
            target_description=target_description,
            max_guesses=max_guesses,
        )

    async def locate_many(
        self,
        image: ImageInput,
        targets: Mapping[str, str],
        *,
        auto_probe: bool = True,
    ) -> Dict[str, LocateResult]:
        """Locate multiple named target descriptions on a single screenshot."""
        page_image = _load_image(image)

        if self.mode_family is None:
            if not auto_probe:
                raise RuntimeError(
                    "mode_family is not set; call probe() first or pass auto_probe=True."
                )

            await self.probe(page_image)

        canvas = _make_canvas(page_image, self.config.canvas_margin_px)
        ticked_canvas = _draw_ruler(canvas)
        full_data_url = _encode_png_data_url(ticked_canvas)

        results: Dict[str, LocateResult] = {}

        for target_id, description in targets.items():
            results[target_id] = await self._locate_with_prepared_full(
                page_image=page_image,
                canvas_size=ticked_canvas.size,
                full_data_url=full_data_url,
                target_description=description,
            )

        return results

    async def _locate_with_prepared_full(
        self,
        *,
        page_image: Image.Image,
        canvas_size: Tuple[int, int],
        full_data_url: str,
        target_description: str,
        max_guesses: Optional[int] = None,
    ) -> LocateResult:
        family = self.mode_family or "choice"
        step1_mode = "choice_10" if family == "choice" else "distribution"
        step2_mode = "choice_20" if family == "choice" else "distribution"

        guesses = []
        g1 = await self._run_single_guess(
            page_image=page_image,
            canvas_size=canvas_size,
            full_data_url=full_data_url,
            target_description=target_description,
            step1_mode=step1_mode,
            step2_mode=step2_mode,
        )
        guesses.append(g1)

        gate_triggered, gate_reasons = _should_retry(
            g1,
            disagreement_frac=self.config.disagreement_frac,
            edge_margin=self.config.edge_margin,
            top3_mass_threshold=self.config.top3_mass_threshold,
        )

        effective_max_guesses = (
            self.config.max_guesses if max_guesses is None else max_guesses
        )

        if gate_triggered and effective_max_guesses > 1:
            retry_count = effective_max_guesses - 1
            extras = await asyncio.gather(
                *(
                    self._run_single_guess(
                        page_image=page_image,
                        canvas_size=canvas_size,
                        full_data_url=full_data_url,
                        target_description=target_description,
                        step1_mode=step1_mode,
                        step2_mode=step2_mode,
                    )
                    for _ in range(retry_count)
                )
            )
            guesses.extend(extras)

        final_x = statistics.median(g["page_xy"][0] for g in guesses)
        final_y = statistics.median(g["page_xy"][1] for g in guesses)
        total_in = sum(g["input_tokens"] for g in guesses)
        total_out = sum(g["output_tokens"] for g in guesses)

        return LocateResult(
            x=round(final_x, 2),
            y=round(final_y, 2),
            step1_xy=(round(g1["step1_page_xy"][0], 2), round(g1["step1_page_xy"][1], 2)),
            guesses_executed=len(guesses),
            gate_triggered=gate_triggered,
            gate_reasons=gate_reasons,
            input_tokens=total_in,
            output_tokens=total_out,
            mode_family=family,
        )

    async def _run_single_guess(
        self,
        *,
        page_image: Image.Image,
        canvas_size: Tuple[int, int],
        full_data_url: str,
        target_description: str,
        step1_mode: str,
        step2_mode: str,
    ) -> Dict[str, Any]:
        canvas_w, canvas_h = canvas_size
        margin = self.config.canvas_margin_px
        page_w, page_h = page_image.size

        s1_hash = _random_hash()
        s1_state = _data_url_state(
            full_data_url, f"{FULL_STATE_TEXT} Ref: {s1_hash}", "full_ticked.png"
        )
        s1_questions = {
            "s1_x": _coordinate_question(
                target_description,
                "x",
                step1_mode,
                zoom=False,
                bin_style=self.config.bin_style,
                query_hash=s1_hash,
            ),
            "s1_y": _coordinate_question(
                target_description,
                "y",
                step1_mode,
                zoom=False,
                bin_style=self.config.bin_style,
                query_hash=s1_hash,
            ),
        }
        s1_response = await self.client.evaluate(s1_state, s1_questions)
        s1_in, s1_out = _extract_usage(s1_response.usage)
        s1_nx, s1_conf_x = _extract_coord_and_confidence(
            s1_response, "s1_x", step1_mode, bin_style=self.config.bin_style
        )
        s1_ny, s1_conf_y = _extract_coord_and_confidence(
            s1_response, "s1_y", step1_mode, bin_style=self.config.bin_style
        )

        step1_page_x = s1_nx * canvas_w - margin
        step1_page_y = s1_ny * canvas_h - margin
        crop_box = _square_crop_box(
            (step1_page_x, step1_page_y), page_w, page_h, self.config.crop_radius_frac
        )
        zoom_image = _zoom_crop_with_ruler(
            page_image, crop_box, zoom_size=self.config.zoom_size
        )

        s2_hash = _random_hash()
        s2_state = _image_state(
            zoom_image, f"{ZOOM_STATE_TEXT} Ref: {s2_hash}", "zoom_crop.png"
        )
        s2_questions = {
            "s2_x": _coordinate_question(
                target_description,
                "x",
                step2_mode,
                zoom=True,
                bin_style=self.config.bin_style,
                query_hash=s2_hash,
            ),
            "s2_y": _coordinate_question(
                target_description,
                "y",
                step2_mode,
                zoom=True,
                bin_style=self.config.bin_style,
                query_hash=s2_hash,
            ),
        }
        s2_response = await self.client.evaluate(s2_state, s2_questions)
        s2_in, s2_out = _extract_usage(s2_response.usage)
        local_x, s2_conf_x = _extract_coord_and_confidence(
            s2_response, "s2_x", step2_mode, bin_style=self.config.bin_style
        )
        local_y, s2_conf_y = _extract_coord_and_confidence(
            s2_response, "s2_y", step2_mode, bin_style=self.config.bin_style
        )

        left, top, right, bottom = crop_box
        crop_side = right - left
        page_x = _clip(left + local_x * crop_side, 0.0, float(page_w))
        page_y = _clip(top + local_y * (bottom - top), 0.0, float(page_h))
        disagreement_px = math.hypot(page_x - step1_page_x, page_y - step1_page_y)

        confs = [c for c in (s1_conf_x, s1_conf_y, s2_conf_x, s2_conf_y) if c is not None]
        min_top3_mass = min(confs) if confs else None

        return {
            "step1_page_xy": (step1_page_x, step1_page_y),
            "page_xy": (page_x, page_y),
            "crop_side_px": crop_side,
            "local_xy": (local_x, local_y),
            "clamped_edges": {
                "left": left <= 0,
                "top": top <= 0,
                "right": right >= page_w,
                "bottom": bottom >= page_h,
            },
            "disagreement_px": disagreement_px,
            "min_top3_mass": min_top3_mass,
            "input_tokens": s1_in + s2_in,
            "output_tokens": s1_out + s2_out,
        }


def _should_retry(
    guess: Mapping[str, Any],
    *,
    disagreement_frac: float,
    edge_margin: float,
    top3_mass_threshold: float,
) -> Tuple[bool, List[str]]:
    reasons: List[str] = []

    if guess["disagreement_px"] > disagreement_frac * guess["crop_side_px"]:
        reasons.append(f"disagreement={guess['disagreement_px']:.0f}px")

    lx, ly = guess["local_xy"]
    clamped = guess["clamped_edges"]
    unclamped_near_edge = (
        (lx < edge_margin and not clamped["left"])
        or (lx > (1.0 - edge_margin) and not clamped["right"])
        or (ly < edge_margin and not clamped["top"])
        or (ly > (1.0 - edge_margin) and not clamped["bottom"])
    )

    if unclamped_near_edge:
        reasons.append(f"near_edge=({lx:.2f},{ly:.2f})")

    min_top3 = guess["min_top3_mass"]

    if min_top3 is not None and min_top3 < top3_mass_threshold:
        reasons.append(f"low_top3_mass={min_top3:.2f}")

    return bool(reasons), reasons


def _bin_definitions(bins: int, bin_style: str) -> List[Tuple[str, str, float]]:
    width = 1.0 / bins
    fmt = ".1f" if bins <= 10 else ".2f"
    defs = []

    for idx in range(bins):
        low = idx * width
        high = (idx + 1) * width
        label = (
            f"Between {low:{fmt}} and {high:{fmt}}"
            if bin_style == "between"
            else f"{low:{fmt}}-{high:{fmt}}"
        )
        defs.append((f"b{idx}", label, (low + high) / 2.0))

    return defs


def _coordinate_question(
    subject: str,
    axis: str,
    mode: str,
    *,
    zoom: bool,
    bin_style: str,
    query_hash: Optional[str] = None,
) -> Any:
    low, high = AXIS_EDGES[axis]
    image_desc = "zoomed crop" if zoom else "image"
    ref = f" [{query_hash[:6]}]" if query_hash else ""

    if mode == "distribution":
        prompt = (
            f"Estimate the normalized {axis}-coordinate of the center of "
            f"{subject} in this {image_desc}. The ruler runs from 0.0 ({low}) "
            f"to 1.0 ({high}). Return the answer as a probability from 0.0 to "
            f"1.0 equal to that point's fractional {axis}-position. Use the "
            f"probability as a continuous coordinate rather than yes/no, and "
            f"do not round.{ref}"
        )

        return decisions.predicate(
            prompt,
            true=f"The point is toward the {high} of the {image_desc}.",
            false=f"The point is toward the {low} of the {image_desc}.",
        )

    bins = int(mode.split("_", 1)[1])
    defs = _bin_definitions(bins, bin_style)
    prompt = (
        f"{axis.upper()} ruler interval (0.0 at {low} to 1.0 at {high}) "
        f"for center of {subject} in this {image_desc}? Choose the single "
        f"interval containing the point.{ref}"
    )
    choices = {key: label for key, label, _ in defs}

    return decisions.choice(prompt, choices)


def _extract_coord_and_confidence(
    response: Any,
    question_id: str,
    mode: str,
    *,
    bin_style: str,
) -> Tuple[float, Optional[float]]:
    answer = response[question_id]

    if mode == "distribution":
        prob = getattr(answer, "probability", None)

        if prob is None:
            return 0.5, None

        return _clip(float(prob), 0.0, 1.0), None

    bins = int(mode.split("_", 1)[1])
    defs = _bin_definitions(bins, bin_style)
    raw_probs = getattr(answer, "probabilities", None) or {}
    probs = [float(raw_probs.get(key, 0.0)) for key, _, _ in defs]
    total = sum(probs)

    if total <= 0.0:
        return 0.5, 0.0

    probs = [p / total for p in probs]
    best_idx = max(range(bins), key=lambda i: probs[i])
    neighbor_indices = [
        i for i in (best_idx - 1, best_idx, best_idx + 1) if 0 <= i < bins
    ]
    local_mass = sum(probs[i] for i in neighbor_indices)
    coord = (
        sum(probs[i] * defs[i][2] for i in neighbor_indices) / local_mass
        if local_mass > 0.0
        else defs[best_idx][2]
    )
    best_adj_triple = max(
        probs[i] + probs[i + 1] + probs[i + 2] for i in range(bins - 2)
    )

    return _clip(coord, 0.0, 1.0), best_adj_triple


def _load_image(image: ImageInput) -> Image.Image:
    if isinstance(image, Image.Image):
        return image.convert("RGB")

    return Image.open(Path(image).expanduser()).convert("RGB")


def _make_canvas(image: Image.Image, margin: int) -> Image.Image:
    canvas = Image.new(
        "RGB",
        (image.width + 2 * margin, image.height + 2 * margin),
        BACKGROUND_RGB,
    )
    canvas.paste(image, (margin, margin))

    return canvas


def _square_crop_box(
    center: Tuple[float, float],
    width: int,
    height: int,
    radius_frac: float,
) -> Tuple[int, int, int, int]:
    side = max(1, min(width, height, round(min(width, height) * 2.0 * radius_frac)))
    half = side / 2.0
    left = _clip(round(center[0] - half), 0, width - side)
    top = _clip(round(center[1] - half), 0, height - side)

    return int(left), int(top), int(left + side), int(top + side)


def _zoom_crop_with_ruler(
    image: Image.Image,
    crop_box: Tuple[int, int, int, int],
    *,
    zoom_size: int,
) -> Image.Image:
    crop = image.crop(crop_box)
    resized = crop.resize((zoom_size, zoom_size), Image.Resampling.LANCZOS)

    return _draw_ruler(resized)


def _draw_ruler(image: Image.Image) -> Image.Image:
    ticked = image.copy()
    draw = ImageDraw.Draw(ticked)
    width, height = ticked.size
    compact = min(width, height) <= 560
    font = _load_font(13 if compact else 15)
    major_len = 14 if compact else 20
    minor_len = 7 if compact else 10
    label_off = 16 if compact else 22
    steps = 40

    for step_index in range(steps + 1):
        fraction = step_index / steps
        major = step_index % 4 == 0
        length = major_len if major else minor_len
        x = min(max(round(fraction * width), 0), width - 1)
        y = min(max(round(fraction * height), 0), height - 1)
        _draw_tick_line(draw, (x, 0, x, length))
        _draw_tick_line(draw, (0, y, length, y))

        if major:
            label = f"{fraction:.1f}"
            _draw_centered_label(draw, label, x, label_off, font, width, height)

            if step_index != 0:
                _draw_centered_label(
                    draw, label, label_off, y, font, width, height, vertical=True
                )

    return ticked


def _draw_tick_line(
    draw: ImageDraw.ImageDraw, bounds: Tuple[int, int, int, int]
) -> None:
    for stroke, color in ((5, (0, 0, 0)), (2, (255, 255, 255))):
        draw.line(bounds, fill=color, width=stroke)


def _draw_centered_label(
    draw: ImageDraw.ImageDraw,
    text: str,
    x: int,
    y: int,
    font: ImageFont.ImageFont,
    width: int,
    height: int,
    *,
    vertical: bool = False,
) -> None:
    bbox = draw.textbbox((0, 0), text, font=font, stroke_width=2)
    text_width = bbox[2] - bbox[0]
    text_height = bbox[3] - bbox[1]

    if vertical:
        draw.text(
            (x, min(max(y - text_height / 2, 2), height - text_height - 2)),
            text,
            font=font,
            fill=(255, 255, 255),
            stroke_width=2,
            stroke_fill=(0, 0, 0),
        )
        return

    text_x = min(max(x - text_width / 2, 2), width - text_width - 2)
    draw.text(
        (text_x, y),
        text,
        font=font,
        fill=(255, 255, 255),
        stroke_width=2,
        stroke_fill=(0, 0, 0),
    )


def _select_probe_fiducials(
    page_image: Image.Image,
    margin: int,
    canvas_size: Tuple[int, int],
    *,
    count: int,
    seed: int,
) -> List[Dict[str, Any]]:
    """Select well-separated, low-clutter fiducial anchor points on any screenshot."""
    page_w, page_h = page_image.size
    canvas_w, canvas_h = canvas_size
    radius = FIDUCIAL_RADIUS_PX
    rng = random.Random(seed)
    anchors = [
        (0.18, 0.22),
        (0.52, 0.50),
        (0.82, 0.78),
        (0.82, 0.22),
        (0.18, 0.78),
        (0.50, 0.18),
    ][:count]
    chosen: List[Dict[str, Any]] = []

    for idx, (ax, ay) in enumerate(anchors):
        best_pt = (int(ax * page_w), int(ay * page_h))
        best_score = float("inf")

        for _ in range(24):
            cx = int(
                _clip(
                    (ax + rng.uniform(-0.08, 0.08)) * page_w,
                    radius + 8,
                    page_w - radius - 8,
                )
            )
            cy = int(
                _clip(
                    (ay + rng.uniform(-0.08, 0.08)) * page_h,
                    radius + 8,
                    page_h - radius - 8,
                )
            )
            patch = page_image.crop((cx - radius, cy - radius, cx + radius, cy + radius))
            stddev = sum(ImageStat.Stat(patch).stddev)

            if stddev < best_score:
                best_score = stddev
                best_pt = (cx, cy)

        canvas_x = best_pt[0] + margin
        canvas_y = best_pt[1] + margin
        chosen.append(
            {
                "label": chr(ord("A") + idx),
                "px": [canvas_x, canvas_y],
                "pct": [canvas_x / canvas_w * 100.0, canvas_y / canvas_h * 100.0],
            }
        )

    return chosen


def _draw_fiducials(
    image: Image.Image, fiducials: Sequence[Mapping[str, Any]]
) -> Image.Image:
    marked = image.copy()
    draw = ImageDraw.Draw(marked)
    font = _load_font(15)
    radius = FIDUCIAL_RADIUS_PX

    for fiducial in fiducials:
        cx, cy = fiducial["px"]
        label = fiducial["label"]
        draw.ellipse(
            (cx - radius, cy - radius, cx + radius, cy + radius),
            fill=FIDUCIAL_FILL,
            outline=FIDUCIAL_OUTLINE,
            width=3,
        )
        bbox = draw.textbbox((0, 0), label, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        draw.text(
            (cx - tw / 2, cy - th / 2 - 1),
            label,
            font=font,
            fill=FIDUCIAL_OUTLINE,
        )

    return marked


def _encode_png_data_url(image: Image.Image) -> str:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")

    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


def _image_state(
    image: Image.Image, text: str, image_name: str
) -> List[Dict[str, Any]]:
    return _data_url_state(_encode_png_data_url(image), text, image_name)


def _data_url_state(
    data_url: str, text: str, image_name: str
) -> List[Dict[str, Any]]:
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": text},
                {"type": "image_url", "image_url": {"url": data_url, "detail": "high"}},
            ],
            "image_file": image_name,
        }
    ]


def _extract_usage(usage: Optional[Mapping[str, Any]]) -> Tuple[int, int]:
    if not usage:
        return 0, 0

    inp = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    out = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)

    return inp, out


def _load_font(size: int) -> ImageFont.ImageFont:
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    ):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue

    return ImageFont.load_default()


def _random_hash() -> str:
    return secrets.token_hex(8)


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))
