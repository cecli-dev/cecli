"""Direct stateless VLM coordinate grounding using normalized 0..1000 coordinates."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import re
import threading
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Optional

from cecli.helpers.computer_use.types import ScreenFrame
from cecli.helpers.computer_use.utils.async_utils import run_awaitable_sync

DEFAULT_GROUNDING_SYSTEM_PROMPT = (
    'Return ONLY JSON {"box": [x1, y1, x2, y2]} using normalized 0..1000 coordinates '
    "(0=left/top, 1000=right/bottom) tightly enclosing the target."
)
DEFAULT_GROUNDING_MAX_TOKENS = 64


@dataclass(frozen=True)
class LocatedPoint:
    """Resolved target coordinates plus optional metadata."""

    x: float
    y: float
    confidence: Optional[float] = None
    raw: Any = None
    step1_xy: Optional[tuple[float, float]] = None
    guesses_executed: Optional[int] = None
    gate_triggered: Optional[bool] = None
    gate_reasons: tuple[str, ...] = ()
    input_tokens: int = 0
    output_tokens: int = 0
    mode_family: Optional[str] = None


_BOX_JSON_RE = re.compile(
    r'\{\s*"(?:box|bbox)"\s*:\s*\[\s*'
    r"(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*"
    r"(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]\s*\}"
)
_XY_BOUNDS_JSON_RE = re.compile(
    r'\{\s*"x1"\s*:\s*(-?\d+(?:\.\d+)?)\s*,\s*"y1"\s*:\s*(-?\d+(?:\.\d+)?)\s*,\s*'
    r'"x2"\s*:\s*(-?\d+(?:\.\d+)?)\s*,\s*"y2"\s*:\s*(-?\d+(?:\.\d+)?)\s*\}'
)
_XY_JSON_RE = re.compile(
    r'\{\s*"x"\s*:\s*(\[[^\]]*\]|-?\d+(?:\.\d+)?)\s*,\s*"y"\s*:\s*(\[[^\]]*\]|-?\d+(?:\.\d+)?)\s*\}'
)
_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")


def parse_norm1000_xy(
    text: str,
    width: int,
    height: int,
) -> Optional[tuple[float, float]]:
    """Parse normalized 0..1000 ``(x, y)`` coordinates and scale to pixels."""

    if not text or width <= 0 or height <= 0:
        return None

    box_match = _BOX_JSON_RE.search(text) or _XY_BOUNDS_JSON_RE.search(text)

    if box_match:
        x1, y1, x2, y2 = (float(box_match.group(i)) for i in range(1, 5))

        if not all(0.0 <= value <= 1000.0 for value in (x1, y1, x2, y2)):
            return None

        nx = (x1 + x2) / 2.0
        ny = (y1 + y2) / 2.0
        x = max(0.0, min(float(width - 1), (nx / 1000.0) * float(width)))
        y = max(0.0, min(float(height - 1), (ny / 1000.0) * float(height)))
        return (x, y)

    match = _XY_JSON_RE.search(text)

    if match:
        nx = _parse_axis_value(match.group(1))
        ny = _parse_axis_value(match.group(2))

        if nx is None or ny is None:
            return None
    else:
        nums = _NUMBER_RE.findall(text)

        if len(nums) < 2:
            return None

        nx, ny = float(nums[0]), float(nums[1])

    if not (0.0 <= nx <= 1000.0 and 0.0 <= ny <= 1000.0):
        return None

    x = max(0.0, min(float(width - 1), (nx / 1000.0) * float(width)))
    y = max(0.0, min(float(height - 1), (ny / 1000.0) * float(height)))
    return (x, y)


class DirectVlmLocator:
    """Stateless single-shot ``norm1000`` locator backed by the active VLM.

    Uses an image-first message layout so providers with prefix caching
    (e.g., Spark vLLM and DeepSeek) reuse the encoded frame KV cache across
    grounding calls. Falls back to ``fallback_locator`` (typically
    ``LalcLocator``) on errors or unparsable responses when provided.
    """

    def __init__(
        self,
        model: Any = None,
        *,
        complete_fn: Optional[Callable[[list[dict[str, Any]], ScreenFrame, str], Any]] = None,
        decision_client: Any = None,
        system_prompt: str = DEFAULT_GROUNDING_SYSTEM_PROMPT,
        max_tokens: int = DEFAULT_GROUNDING_MAX_TOKENS,
        temperature: float = 0.0,
        reasoning_effort: Optional[str] = "none",
        cache_max: int = 0,
        timeout_s: float = 15.0,
    ) -> None:
        self.model = model
        self._complete_fn = complete_fn
        self.decision_client = decision_client
        self.system_prompt = system_prompt
        self.max_tokens = max(16, int(max_tokens))
        self.temperature = float(temperature)
        self.reasoning_effort = reasoning_effort
        self._grounding_cache: OrderedDict[tuple[bytes, str], LocatedPoint] = OrderedDict()
        self._grounding_cache_max = max(0, int(cache_max))
        self._cache_hits = 0
        self._cache_misses = 0
        self._cache_lock = threading.Lock()
        self._inflight: dict[tuple[bytes, str], Future[LocatedPoint]] = {}
        self._prefetch_executor: Optional[ThreadPoolExecutor] = None
        self.timeout_s = max(1.0, float(timeout_s))

    @property
    def grounding_stats(self) -> dict[str, int]:
        """Return grounding cache hit/miss counters."""

        return {
            "hits": self._cache_hits,
            "misses": self._cache_misses,
            "size": len(self._grounding_cache),
        }

    def locate(
        self,
        frame: ScreenFrame,
        description: str,
        *,
        session_id: Optional[str] = None,
        cursor_xy: Optional[tuple[float, float]] = None,
        refine: bool = True,
        max_guesses: Optional[int] = None,
    ) -> LocatedPoint:
        """Synchronously resolve ``description`` to pixel coordinates in ``frame``."""

        return run_awaitable_sync(
            self.allocate(
                frame,
                description,
                session_id=session_id,
                cursor_xy=cursor_xy,
                refine=refine,
                max_guesses=max_guesses,
            )
        )

    async def allocate(
        self,
        frame: ScreenFrame,
        description: str,
        *,
        session_id: Optional[str] = None,
        cursor_xy: Optional[tuple[float, float]] = None,
        refine: bool = True,
        max_guesses: Optional[int] = None,
    ) -> LocatedPoint:
        """Asynchronously resolve ``description`` to pixel coordinates in ``frame``."""

        use_cache = self._grounding_cache_max > 0
        cache_key: Optional[tuple[bytes, str]] = None

        if use_cache or self._inflight:
            cache_key = self._cache_key(frame, description)

        if use_cache and cache_key is not None:
            cached = self._lookup_cache(cache_key)

            if cached is not None:
                return cached

        inflight: Optional[Future[LocatedPoint]] = None

        if cache_key is not None:
            with self._cache_lock:
                inflight = self._inflight.get(cache_key)

        if inflight is not None:
            try:
                return await asyncio.wait_for(asyncio.wrap_future(inflight), timeout=self.timeout_s)
            except Exception:
                if use_cache and cache_key is not None:
                    cached = self._lookup_cache(cache_key)

                    if cached is not None:
                        return cached

        messages = self._build_messages(frame, description)

        guesses = 1
        total_in = 0
        total_out = 0
        text, in_tokens, out_tokens, raw = await asyncio.wait_for(
            self._complete(messages, frame, description),
            timeout=self.timeout_s,
        )
        total_in += in_tokens
        total_out += out_tokens
        point = parse_norm1000_xy(text, frame.width, frame.height)

        if point is None:
            guesses = 2
            retry_messages = list(messages) + [
                {"role": "assistant", "content": text},
                {
                    "role": "user",
                    "content": (
                        'Return ONLY JSON {"x": int, "y": int} using normalized 0..1000 coordinates. No prose.'
                    ),
                },
            ]
            text, retry_in, retry_out, raw = await asyncio.wait_for(
                self._complete(retry_messages, frame, description),
                timeout=self.timeout_s,
            )
            total_in += retry_in
            total_out += retry_out
            point = parse_norm1000_xy(text, frame.width, frame.height)

        if point is None:
            raise ValueError(f"Could not parse norm1000 coordinates from {text!r}")

        located = LocatedPoint(
            x=point[0],
            y=point[1],
            confidence=1.0,
            raw=raw,
            guesses_executed=guesses,
            gate_triggered=False,
            input_tokens=total_in,
            output_tokens=total_out,
            mode_family="direct_vlm_norm1000",
        )
        if use_cache and cache_key is not None:
            self._store_cache(cache_key, located)
        return located

    def locate_near_point(
        self,
        frame: ScreenFrame,
        description: str,
        cursor_xy: tuple[float, float],
        *,
        session_id: Optional[str] = None,
        refine: bool = False,
        max_guesses: Optional[int] = None,
    ) -> LocatedPoint:
        """Resolve ``description`` near ``cursor_xy`` using the same direct VLM call."""

        return self.locate(
            frame,
            description,
            session_id=session_id,
            cursor_xy=cursor_xy,
            refine=refine,
            max_guesses=max_guesses,
        )

    async def _ensure_probed_async(self, frame: ScreenFrame) -> None:
        """No-op compatibility hook for callers expecting ``LalcLocator`` probing."""

        return None

    def prefetch(self, frame: ScreenFrame, description: str) -> None:
        """Start resolving ``description`` in the background to overlap with planning."""

        if not description or not frame.png:
            return

        cache_key = self._cache_key(frame, description)

        with self._cache_lock:
            if cache_key in self._grounding_cache or cache_key in self._inflight:
                return

            if self._prefetch_executor is None:
                self._prefetch_executor = ThreadPoolExecutor(
                    max_workers=2,
                    thread_name_prefix="cecli-dvlm-prefetch",
                )

            future = self._prefetch_executor.submit(
                self._run_prefetch,
                frame,
                description,
                cache_key,
            )
            self._inflight[cache_key] = future

    def _run_prefetch(
        self,
        frame: ScreenFrame,
        description: str,
        cache_key: tuple[bytes, str],
    ) -> LocatedPoint:
        try:
            messages = self._build_messages(frame, description)
            text, in_tokens, out_tokens, raw = run_awaitable_sync(
                self._complete(messages, frame, description)
            )
            point = parse_norm1000_xy(text, frame.width, frame.height)

            if point is None:
                raise ValueError(f"Could not parse norm1000 coordinates from {text!r}")

            located = LocatedPoint(
                x=point[0],
                y=point[1],
                confidence=1.0,
                raw=raw,
                guesses_executed=1,
                gate_triggered=False,
                input_tokens=in_tokens,
                output_tokens=out_tokens,
                mode_family="direct_vlm_norm1000",
            )
            self._store_cache(cache_key, located)
            return located
        finally:
            with self._cache_lock:
                self._inflight.pop(cache_key, None)

    def _build_messages(self, frame: ScreenFrame, description: str) -> list[dict[str, Any]]:
        encoded = base64.b64encode(frame.png).decode("ascii")
        mime = _detect_image_mime(frame.png)
        data_url = f"data:{mime};base64,{encoded}"
        return [
            {"role": "system", "content": self.system_prompt},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"Target: {description}"},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            },
        ]

    async def _complete(
        self,
        messages: list[dict[str, Any]],
        frame: ScreenFrame,
        description: str,
    ) -> tuple[str, int, int, Any]:
        if self._complete_fn is not None:
            result = self._complete_fn(messages, frame, description)

            if inspect.isawaitable(result):
                result = await result

            return _extract_completion_result(result)

        if self.model is None:
            raise RuntimeError("DirectVlmLocator requires a model or complete_fn")

        override_kwargs = self._build_override_kwargs(self.reasoning_effort)

        try:
            _hash, response = await self.model.send_completion(
                messages,
                functions=None,
                stream=False,
                temperature=self.temperature,
                max_tokens=self.max_tokens,
                override_kwargs=override_kwargs,
            )
        except Exception as exc:
            if self.reasoning_effort == "none" and _is_minimal_thinking_error(exc):
                retry_kwargs = self._build_override_kwargs("low")
                _hash, response = await self.model.send_completion(
                    messages,
                    functions=None,
                    stream=False,
                    temperature=self.temperature,
                    max_tokens=max(self.max_tokens, 256),
                    override_kwargs=retry_kwargs,
                )
            else:
                raise

        return _extract_completion_result(response)

    def _build_override_kwargs(self, effort: Optional[str]) -> dict[str, Any]:
        builder = getattr(self.model, "build_reasoning_kwargs", None)
        if callable(builder):
            return builder(effort)

        return {"reasoning_effort": effort} if effort else {}

    def _cache_key(self, frame: ScreenFrame, description: str) -> tuple[bytes, str]:
        normalized = " ".join(str(description or "").lower().split())
        digest = hashlib.sha256(frame.png).digest()
        return (digest, normalized)

    def _lookup_cache(self, key: tuple[bytes, str]) -> Optional[LocatedPoint]:
        if self._grounding_cache_max <= 0:
            return None

        hit = self._grounding_cache.get(key)

        if hit is not None:
            self._grounding_cache.move_to_end(key)
            self._cache_hits += 1
            return hit

        self._cache_misses += 1
        return None

    def _store_cache(self, key: tuple[bytes, str], value: LocatedPoint) -> None:
        if self._grounding_cache_max <= 0:
            return

        self._grounding_cache[key] = value
        self._grounding_cache.move_to_end(key)

        while len(self._grounding_cache) > self._grounding_cache_max:
            self._grounding_cache.popitem(last=False)


def _extract_completion_result(response: Any) -> tuple[str, int, int, Any]:
    if isinstance(response, str):
        return (response, 0, 0, response)

    text = ""
    in_tokens = 0
    out_tokens = 0

    choices = getattr(response, "choices", None)

    if choices is None and isinstance(response, dict):
        choices = response.get("choices")

    if choices:
        first = choices[0]
        message = getattr(first, "message", None)

        if message is None and isinstance(first, dict):
            message = first.get("message")

        content = getattr(message, "content", None)

        if content is None and isinstance(message, dict):
            content = message.get("content")

        text = str(content or "")

    usage = getattr(response, "usage", None)

    if usage is None and isinstance(response, dict):
        usage = response.get("usage")

    if usage is not None:
        if isinstance(usage, dict):
            in_tokens = int(usage.get("prompt_tokens") or 0)
            out_tokens = int(usage.get("completion_tokens") or 0)
        else:
            in_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
            out_tokens = int(getattr(usage, "completion_tokens", 0) or 0)

    return (text, in_tokens, out_tokens, response)


def _is_minimal_thinking_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "minimal" in msg and "thinking" in msg


def _detect_image_mime(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"

    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"

    return "image/png"


def _parse_axis_value(raw: str) -> Optional[float]:
    nums = [float(n) for n in _NUMBER_RE.findall(raw)]

    if not nums:
        return None

    if len(nums) == 1:
        return nums[0]

    return (nums[0] + nums[-1]) / 2.0
