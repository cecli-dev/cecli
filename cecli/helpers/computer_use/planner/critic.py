"""Structured critic and speculative-locator helpers for computer-use planning."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from cecli.helpers.computer_use.planner.content import encode_planner_frame
from cecli.helpers.computer_use.planner.parsing import compact_json, extract_json_object
from cecli.helpers.computer_use.types import GoalState

CRITIC_STATUSES = frozenset({"ok", "caution", "off_track"})
MAX_LOCATOR_SUGGESTIONS = 3
CLEAR_COUNTDOWN_TURNS = 4
MAX_RECENT_WINDOWS = 5
MAX_RECENT_ACTIONS = 2

CRITIC_SYSTEM_PROMPT = (
    "Review the current screenshot, goal, active window, and last action.\n"
    "Respond with ONLY a single JSON object matching this schema:\n"
    '{"status": "ok" | "caution" | "off_track", "caution": "", "clear": false, "done": false, "done_summary": ""}\n\n'
    "Rules:\n"
    '- status "ok": on track; leave "caution" empty.\n'
    '- status "caution": minor risk (screen unchanged, skipped wait, possible mismatch). '
    'Give one short sentence in "caution".\n'
    '- status "off_track": clear error (wrong app/window, unintended dialog, search instead of app, '
    "or repeating the same recent action(s) in a loop even if the screen changes). "
    'Give one short course-correction sentence in "caution".\n'
    '- "clear": set true when old screenshots are no longer needed and history should be compacted '
    "(especially during a clear countdown). Set false if earlier visuals are still required."
    "\n"
    '- "done": set true ONLY during a completion review when the full goal '
    'plus success criteria are satisfied. Include a short "done_summary" when true; '
    "when false during a done review, ALWAYS give clear, "
    'concrete step-by-step instructions in "caution" for what to do next to complete the task.'
)

DONE_REVIEW_SYSTEM_PROMPT = (
    "Review the current screenshot against the stated goal, success criteria, "
    "active window, and visible windows.\n"
    "Respond with ONLY a single JSON object matching this schema:\n"
    '{"status": "ok" | "caution" | "off_track", "caution": "", "clear": false, "done": false, "done_summary": ""}\n\n'
    "Rules:\n"
    "- Base your decision only on what is currently visible in the screenshot, "
    '"Active window", and "Visible windows". Trust "Active window" over prior history '
    "and treat anything absent from them as not currently open.\n"
    "- Grade strictly against the stated goal and success criteria. Do not invent "
    "new requirements or demand unrequested extra steps or polish.\n"
    '- Set "done": true and "status": "ok" with a short "done_summary" when the stated '
    "goal and success criteria are satisfied.\n"
    '- Set "done": false and "status": "caution" (or "off_track") with clear, concrete '
    'step-by-step next instructions in "caution" whenever rejecting a done state.'
)


@dataclass(frozen=True)
class CriticFeedback:
    """Parsed structured output from one background critic pass."""

    status: str = "ok"
    caution: str = ""
    locator: tuple[str, ...] = field(default_factory=tuple)
    clear: bool = False
    observed_step: Optional[int] = None
    observed_window: Optional[str] = None
    observed_ts: Optional[str] = None
    done: bool = False
    done_summary: str = ""

    def has_signal(self) -> bool:
        """Return True when the feedback carries a warning or locator hint."""

        return bool(self.caution or self.clear or self.done or self.status != "ok")

    def format_for_prompt(self, *, window_note: Optional[str] = None) -> Optional[str]:
        """Render feedback as a compact note for injection into the next step."""

        include_window = bool(window_note) and self.status == "off_track"

        if not self.caution and not include_window:
            return None

        parts: list[str] = []
        meta_parts: list[str] = []

        if self.observed_step is not None:
            meta_parts.append(f"step {self.observed_step}")

        if self.observed_window:
            meta_parts.append(f"active={self.observed_window!r}")

        if self.observed_ts:
            meta_parts.append(self.observed_ts)

        if meta_parts:
            parts.append(f"[Critic review of {' | '.join(meta_parts)}]")

        if self.caution:
            label = "Critic off-track warning" if self.status == "off_track" else "Critic caution"
            parts.append(f"{label}: {self.caution}")

        if include_window and window_note:
            parts.append(window_note)

        return "\n".join(parts)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation."""

        data: dict[str, Any] = {
            "status": self.status,
            "caution": self.caution,
            "locator": list(self.locator),
            "clear": self.clear,
        }

        if self.observed_step is not None:
            data["observed_step"] = self.observed_step

        if self.observed_window is not None:
            data["observed_window"] = self.observed_window

        if self.observed_ts is not None:
            data["observed_ts"] = self.observed_ts

        if self.done:
            data["done"] = True

        if self.done_summary:
            data["done_summary"] = self.done_summary

        return data


def parse_critic_response(raw: Any) -> CriticFeedback:
    """Parse a mapping or raw model text into :class:`CriticFeedback`.

    Accepts both the full schema ``{"status", "caution", "locator"}`` and
    minimal payloads such as ``{"caution": "..."}`` or ``{"locator": [...]}``.
    Never raises on malformed output; returns an empty ``"ok"`` feedback instead.
    """

    data: Optional[Mapping[str, Any]] = None

    if isinstance(raw, CriticFeedback):
        return raw

    if isinstance(raw, Mapping):
        data = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            extracted = json.loads(extract_json_object(raw))
        except Exception:
            extracted = None

        if isinstance(extracted, Mapping):
            data = extracted

    if data is None:
        return CriticFeedback()

    caution = str(data.get("caution") or "").strip()
    locator = _normalize_locators(data.get("locator"))
    raw_status = str(data.get("status") or "").strip().lower()

    if raw_status in CRITIC_STATUSES:
        status = raw_status
    elif caution:
        status = "caution"
    else:
        status = "ok"

    raw_clear = data.get("clear", False)
    clear = raw_clear if isinstance(raw_clear, bool) else str(raw_clear).strip().lower() == "true"

    raw_done = data.get("done", False)
    done = raw_done if isinstance(raw_done, bool) else str(raw_done).strip().lower() == "true"
    done_summary = str(data.get("done_summary") or "").strip()

    return CriticFeedback(
        status=status,
        caution=caution,
        locator=locator,
        clear=clear,
        done=done,
        done_summary=done_summary,
    )


def should_run_critic(
    state: GoalState,
    *,
    last_active_window: Optional[str] = None,
    steps_since_clear: int = 0,
    clear_threshold: int = 0,
) -> bool:
    """Return True when the current state warrants a background critic check."""

    last_action = state.last_action or {}

    if not last_action:
        return False

    if last_action.get("action") == "note":
        return True

    if last_action.get("screen_unchanged"):
        return True

    if last_action.get("status") in ("error", "timeout", "failed"):
        return True

    message = str(last_action.get("message") or "").lower()

    if (
        "skipped redundant wait" in message
        or "boundary" in message
        or "clipboard: empty" in message
        or "clipboard: unchanged" in message
    ):
        return True

    if (
        state.active_window is not None
        and last_active_window is not None
        and state.active_window != last_active_window
    ):
        return True

    if clear_threshold > 0 and steps_since_clear >= clear_threshold:
        return True

    return False


def clear_countdown_remaining(
    steps_since_clear: int,
    clear_threshold: int,
    countdown_turns: int = CLEAR_COUNTDOWN_TURNS,
) -> Optional[int]:
    """Return turns remaining before forced history clear, or None if not in countdown."""

    if clear_threshold <= 0 or steps_since_clear < clear_threshold:
        return None

    overdue = steps_since_clear - clear_threshold
    return max(0, countdown_turns - overdue)


class WindowStateTracker:
    """Persist recent window snapshots so off-track recoveries can restore context."""

    def __init__(self, max_recent: int = MAX_RECENT_WINDOWS) -> None:
        self.max_recent = max(1, int(max_recent))
        self.step: int = 0
        self.active_window: Optional[str] = None
        self.windows: tuple[str, ...] = ()
        self.recent_windows: list[str] = []

    def record(self, state: GoalState) -> None:
        """Update tracker with the window state observed in *state*."""

        self.step = int(state.step or self.step)

        if state.active_window:
            self.active_window = state.active_window

            if not self.recent_windows or self.recent_windows[-1] != state.active_window:
                self.recent_windows.append(state.active_window)

                if len(self.recent_windows) > self.max_recent:
                    self.recent_windows = self.recent_windows[-self.max_recent :]

        if state.windows:
            self.windows = tuple(state.windows)

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of the persisted window state."""

        return {
            "step": self.step,
            "active_window": self.active_window,
            "windows": list(self.windows),
            "recent_windows": list(self.recent_windows),
        }

    def reset(self) -> None:
        """Clear all tracked window state."""

        self.step = 0
        self.active_window = None
        self.windows = ()
        self.recent_windows = []


def format_window_state(snapshot: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Format a persisted window snapshot as a compact prompt note."""

    if not snapshot:
        return None

    parts: list[str] = []
    step = snapshot.get("step")
    active = snapshot.get("active_window")
    windows = snapshot.get("windows") or []
    recent = snapshot.get("recent_windows") or []

    if active:
        parts.append(f"active={active!r}")

    if windows:
        shown = ", ".join(str(w) for w in list(windows)[:6])
        parts.append(f"open=[{shown}]")

    if recent:
        trail = " -> ".join(str(w) for w in recent)
        parts.append(f"recent={trail}")

    if not parts:
        return None

    prefix = f"Saved window state (step {step}): " if step else "Saved window state: "
    return prefix + "; ".join(parts)


def build_critic_messages(
    state: GoalState,
    *,
    clear_countdown: Optional[int] = None,
    window_state: Optional[Mapping[str, Any]] = None,
    input_tokens: Optional[int] = None,
    steps_since_clear: Optional[int] = None,
    clear_threshold: Optional[int] = None,
    grader_note: Optional[str] = None,
    recent_actions: Optional[Sequence[Mapping[str, Any]]] = None,
    challenges: Optional[Sequence[str]] = None,
    is_done_review: bool = False,
) -> list[dict[str, Any]]:
    """Build compact multimodal messages for a background critic call."""

    sections = [
        f"Goal: {state.goal}",
        f"Step: {state.step}/{state.max_steps}",
    ]

    if state.success_criteria:
        sections.append(f"Success criteria: {state.success_criteria}")

    if state.active_window:
        sections.append(f"Active window: {state.active_window}")

    if state.windows:
        sections.append(f"Visible windows: {', '.join(state.windows)}")

    if not is_done_review:
        window_note = format_window_state(window_state)

        if window_note:
            sections.append(window_note)

    if challenges:
        challenge_lines = "\n".join(f"- {item}" for item in challenges if str(item).strip())

        if challenge_lines:
            sections.append(f"Logged challenges:\n{challenge_lines}")

    if grader_note:
        sections.append(grader_note)

    if input_tokens is not None:
        token_note = f"Planner token usage: {input_tokens:,} input tokens"

        if steps_since_clear is not None and clear_threshold:
            token_note += (
                f" ({steps_since_clear} turns since last clear; "
                f"aim to compact every {clear_threshold} turns to keep token usage low)"
            )

        sections.append(token_note + ".")

    if clear_countdown is not None:
        if clear_countdown <= 1:
            sections.append(
                "Clear target: at/past the recommended clear interval. "
                'Set "clear": true as soon as old screenshots are no longer needed to keep token usage low.'
            )
        else:
            sections.append(
                f"Clear target: {clear_countdown} turns into the recommended clear window. "
                'Set "clear": true if old screenshots are no longer needed to keep token usage low.'
            )

    if recent_actions:
        recent_lines = ["Recent actions (oldest to newest):"]

        for entry in list(recent_actions)[-MAX_RECENT_ACTIONS:]:
            entry_step = entry.get("step")
            payload = entry.get("action", entry)
            prefix = f"- step {entry_step}: " if entry_step is not None else "- "
            recent_lines.append(f"{prefix}{compact_json(payload)}")

        sections.append("\n".join(recent_lines))

    if state.last_action:
        sections.append(f"Last action: {compact_json(state.last_action)}")

    user_content: list[dict[str, Any]] = []

    if state.frame is not None and state.frame.png:
        data_url = encode_planner_frame(state.frame.png, state.cursor_xy)
        user_content.append(
            {
                "type": "image_url",
                "image_url": {"url": data_url, "detail": "high"},
            }
        )

    user_content.append({"type": "text", "text": "\n".join(sections)})

    system_prompt = DONE_REVIEW_SYSTEM_PROMPT if is_done_review else CRITIC_SYSTEM_PROMPT
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]


def _normalize_locators(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()

    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        return ()

    result: list[str] = []
    seen: set[str] = set()

    for item in items:
        text = str(item or "").strip()

        if not text:
            continue

        key = text.lower()

        if key in seen:
            continue

        seen.add(key)
        result.append(text)

        if len(result) >= MAX_LOCATOR_SUGGESTIONS:
            break

    return tuple(result)
