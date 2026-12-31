"""Configuration resolution for computer-use goal loops."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional

from cecli.helpers import nested
from cecli.helpers.llms.media import supports_media

DEFAULT_MAX_STEPS = 4096
DEFAULT_LEASE_TTL_MS = 60000
DEFAULT_TIMEOUT_S: Optional[float] = None
DEFAULT_POST_ACTION_DELAY_MS = 50
DEFAULT_STUCK_REPEAT_LIMIT = 3
DEFAULT_REASONING_EFFORT = "none"
DEFAULT_SAVE_TRANSCRIPT = False
DEFAULT_GROUNDING_MODE = "direct_vlm"
DEFAULT_CLICK_REFINE = True
DEFAULT_CLICK_REFINE_WINDOW = 10
DEFAULT_SINGLE_VLM = True
DEFAULT_STREAMING = True
DEFAULT_LOOKAHEAD_AFTER_FIRST_ACTION = True
DEFAULT_ENABLE_SLOT_B_RACE = False
DEFAULT_SCREEN_CHANGE_THRESHOLD = 18.0
DEFAULT_VERIFY_DONE = True


class ComputerUseConfigError(ValueError):
    """Raised when computer-use config cannot produce a vision-capable loop."""


@dataclass(frozen=True)
class ComputerUseSettings:
    """Resolved runtime settings for one computer-use goal loop."""

    enabled: bool
    planner_model: Any
    planner_role: str
    decisions_config: Any
    max_steps: int = DEFAULT_MAX_STEPS
    owner: str = "cecli"
    lease_ttl_ms: int = DEFAULT_LEASE_TTL_MS
    timeout_s: Optional[float] = DEFAULT_TIMEOUT_S
    post_action_delay_ms: int = DEFAULT_POST_ACTION_DELAY_MS
    stuck_repeat_limit: int = DEFAULT_STUCK_REPEAT_LIMIT
    debug: bool = False
    save_transcript: bool = DEFAULT_SAVE_TRANSCRIPT
    planner_model_name: Optional[str] = None
    reasoning_effort: Optional[str] = DEFAULT_REASONING_EFFORT
    thinking_tokens: Optional[Any] = None
    grounding_mode: str = DEFAULT_GROUNDING_MODE
    grounding_model: Optional[Any] = None
    capture_max_side: Optional[int] = None
    capture_quality: Optional[int] = None
    click_refine: bool = DEFAULT_CLICK_REFINE
    click_refine_window: int = DEFAULT_CLICK_REFINE_WINDOW
    single_vlm: bool = DEFAULT_SINGLE_VLM
    streaming: bool = DEFAULT_STREAMING
    lookahead_after_first_action: bool = DEFAULT_LOOKAHEAD_AFTER_FIRST_ACTION
    enable_slot_b_race: bool = DEFAULT_ENABLE_SLOT_B_RACE
    screen_change_threshold: float = DEFAULT_SCREEN_CHANGE_THRESHOLD
    verify_done: bool = DEFAULT_VERIFY_DONE


def parse_computer_use_config(agent_config: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Normalize boolean or nested ``computer_use`` config into canonical fields."""

    config = agent_config or {}
    raw = nested.getter(config, "computer_use", False)

    if isinstance(raw, Mapping):
        settings = dict(raw)
        enabled = bool(settings.get("enabled", settings.get("enable", True)))
    else:
        prior_settings = nested.getter(config, "computer_use_settings", None)
        settings = dict(prior_settings) if isinstance(prior_settings, Mapping) else {}
        enabled = bool(raw)

    decisions = _first_alias(
        config,
        "computer_use_decisions",
        "computer_decisions",
        default=None,
    )

    if decisions is None:
        decisions = _first_alias(
            settings,
            "decisions",
            "decision_model",
            "decision_model_config",
            default=None,
        )

    max_steps = _first_alias(
        settings,
        "max_steps",
        "step_budget",
        default=DEFAULT_MAX_STEPS,
    )
    model = _first_alias(
        settings,
        "model",
        "planner_model",
        "computer_model",
        "computer-model",
        default=None,
    )

    if model is None:
        model = _first_alias(
            config,
            "computer_model",
            "computer-model",
            default=None,
        )

    owner = _first_alias(settings, "owner", default="cecli")
    lease_ttl_ms = _first_alias(
        settings,
        "lease_ttl_ms",
        "lease_ttl",
        default=DEFAULT_LEASE_TTL_MS,
    )
    debug = bool(_first_alias(settings, "debug", default=False))
    reasoning_effort = _first_alias(
        settings,
        "reasoning_effort",
        "reasoning-effort",
        default=DEFAULT_REASONING_EFFORT,
    )
    thinking_tokens = _first_alias(
        settings,
        "thinking_tokens",
        "thinking-tokens",
        default=None,
    )
    timeout_s = _first_alias(settings, "timeout_s", "timeout", default=DEFAULT_TIMEOUT_S)
    post_action_delay_ms = _first_alias(
        settings,
        "post_action_delay_ms",
        "action_delay_ms",
        default=DEFAULT_POST_ACTION_DELAY_MS,
    )
    stuck_repeat_limit = _first_alias(
        settings,
        "stuck_repeat_limit",
        "repeat_limit",
        default=DEFAULT_STUCK_REPEAT_LIMIT,
    )

    return {
        "enabled": enabled,
        "settings": settings,
        "decisions": decisions,
        "max_steps": _positive_int(max_steps, DEFAULT_MAX_STEPS),
        "owner": str(owner),
        "lease_ttl_ms": _positive_int(lease_ttl_ms, DEFAULT_LEASE_TTL_MS),
        "timeout_s": _positive_float(timeout_s, 0.0) or None if timeout_s is not None else None,
        "post_action_delay_ms": _non_negative_int(
            post_action_delay_ms, DEFAULT_POST_ACTION_DELAY_MS
        ),
        "stuck_repeat_limit": _positive_int(stuck_repeat_limit, DEFAULT_STUCK_REPEAT_LIMIT),
        "debug": debug,
        "save_transcript": bool(
            _first_alias(
                settings,
                "save_transcript",
                "debug_transcript",
                default=DEFAULT_SAVE_TRANSCRIPT,
            )
        ),
        "model": model,
        "reasoning_effort": reasoning_effort,
        "thinking_tokens": thinking_tokens,
        "capture_max_side": (
            _positive_int(
                _first_alias(
                    settings,
                    "capture_max_side",
                    "capture-max-side",
                    "screenshot_max_side",
                    default=None,
                ),
                0,
            )
            or None
        ),
        "capture_quality": (
            _positive_int(
                _first_alias(
                    settings,
                    "capture_quality",
                    "capture-quality",
                    "screenshot_quality",
                    default=None,
                ),
                0,
            )
            or None
        ),
        "grounding_model": _first_alias(
            settings,
            "grounding_model",
            "grounding-model",
            "locator_model",
            "locator-model",
            default=None,
        ),
        "grounding_mode": DEFAULT_GROUNDING_MODE,
        "click_refine": bool(
            _first_alias(settings, "click_refine", "click-refine", default=DEFAULT_CLICK_REFINE)
        ),
        "click_refine_window": _positive_int(
            _first_alias(
                settings,
                "click_refine_window",
                "click-refine-window",
                default=DEFAULT_CLICK_REFINE_WINDOW,
            ),
            DEFAULT_CLICK_REFINE_WINDOW,
        ),
        "single_vlm": True,
        "streaming": True,
        "lookahead_after_first_action": True,
        "enable_slot_b_race": _bool_value(
            _first_alias(
                settings,
                "enable_slot_b_race",
                "slot_b_race",
                "slot-b-race",
                default=DEFAULT_ENABLE_SLOT_B_RACE,
            ),
            DEFAULT_ENABLE_SLOT_B_RACE,
        ),
        "screen_change_threshold": _non_negative_float(
            _first_alias(
                settings,
                "screen_change_threshold",
                "screen-change-threshold",
                default=DEFAULT_SCREEN_CHANGE_THRESHOLD,
            ),
            DEFAULT_SCREEN_CHANGE_THRESHOLD,
        ),
        "verify_done": True,
    }


def resolve_computer_use_settings(coder: Any) -> ComputerUseSettings:
    """Resolve planner model, decision config, and loop limits for *coder*."""

    agent_config = getattr(coder, "agent_config", None) or {}
    parsed = parse_computer_use_config(agent_config)
    main_model = getattr(coder, "main_model", None)
    model_override = parsed.get("model")

    if model_override:
        planner_model = _resolve_planner_model_override(model_override, main_model)
        planner_role = "computer_model"
    else:
        planner_model, planner_role = select_vision_planner_model(main_model)

    planner_model = _apply_planner_reasoning_settings(
        planner_model,
        reasoning_effort=parsed["reasoning_effort"],
        thinking_tokens=parsed["thinking_tokens"],
    )
    single_vlm = True
    decisions_config = None
    grounding_model_override = parsed.get("grounding_model")
    grounding_model = (
        _resolve_planner_model_override(grounding_model_override, main_model)
        if grounding_model_override
        else None
    )

    return ComputerUseSettings(
        enabled=bool(parsed["enabled"]),
        planner_model=planner_model,
        planner_role=planner_role,
        planner_model_name=getattr(planner_model, "name", None),
        decisions_config=decisions_config,
        max_steps=parsed["max_steps"],
        owner=parsed["owner"],
        lease_ttl_ms=parsed["lease_ttl_ms"],
        timeout_s=parsed["timeout_s"],
        post_action_delay_ms=parsed["post_action_delay_ms"],
        stuck_repeat_limit=parsed["stuck_repeat_limit"],
        debug=bool(parsed["debug"] or nested.getter(coder, "args.debug")),
        save_transcript=bool(
            parsed["save_transcript"] or parsed["debug"] or nested.getter(coder, "args.debug")
        ),
        reasoning_effort=parsed["reasoning_effort"],
        thinking_tokens=parsed["thinking_tokens"],
        grounding_mode=parsed["grounding_mode"],
        grounding_model=grounding_model,
        capture_max_side=parsed["capture_max_side"],
        capture_quality=parsed["capture_quality"],
        click_refine=bool(parsed["click_refine"]),
        click_refine_window=parsed["click_refine_window"],
        single_vlm=single_vlm,
        streaming=True,
        lookahead_after_first_action=True,
        enable_slot_b_race=parsed["enable_slot_b_race"],
        screen_change_threshold=parsed["screen_change_threshold"],
        verify_done=True,
    )


def select_vision_planner_model(main_model: Any) -> tuple[Any, str]:
    """Pick the first vision-capable model in weak -> agent -> main order."""

    if main_model is None:
        raise ComputerUseConfigError(
            "Computer use requires a vision-capable model in the weak -> agent -> model chain."
        )

    weak_model = getattr(main_model, "weak_model", None) or main_model
    agent_model = getattr(main_model, "agent_model", None) or main_model
    candidates = (
        ("weak_model", weak_model),
        ("agent_model", agent_model),
        ("model", main_model),
    )
    seen = set()

    for role, model in candidates:
        if model is None or id(model) in seen:
            continue

        seen.add(id(model))

        if _model_supports_vision(model):
            actual_role = "model" if model is main_model else role
            return model, actual_role

    names = ", ".join(
        str(getattr(model, "name", role)) for role, model in candidates if model is not None
    )
    raise ComputerUseConfigError(
        "Computer use requires a vision-capable model; none of the weak, agent, or "
        f"main models advertise image support ({names})."
    )


def resolve_decisions_config(raw: Any) -> Any:
    """Return a vision-capable decisions config from *raw* or the global config."""

    from cecli.helpers.decisions import DecisionsConfig, get_config

    if raw is None:
        config = get_config()
    elif isinstance(raw, DecisionsConfig):
        config = raw
    elif isinstance(raw, Mapping):
        config = DecisionsConfig.from_dict(dict(raw))
    else:
        raise ComputerUseConfigError(
            "computer_use decision model config must be a mapping or DecisionsConfig."
        )

    if not getattr(config, "supports_images", True):
        raise ComputerUseConfigError(
            "Computer use requires a vision-capable decision model; set "
            "supports_images: true in the decision model configuration."
        )

    return config


def _resolve_planner_model_override(model_override: Any, main_model: Any) -> Any:
    """Resolve a configured planner model override and verify image support."""

    from cecli.models import Model

    if isinstance(model_override, str):
        sentinel_model = _resolve_model_sentinel(model_override, main_model)

        if sentinel_model is not None:
            planner_model = sentinel_model
        elif main_model is None:
            planner_model = Model(model_override)
        else:
            planner_model = Model(model_override, from_model=main_model)
    else:
        planner_model = model_override

    if not _model_supports_vision(planner_model):
        name = getattr(planner_model, "name", model_override)
        raise ComputerUseConfigError(
            "Computer use requires a vision-capable computer_use model; "
            f"configured model {name!r} does not advertise image support."
        )

    return planner_model


def _resolve_model_sentinel(value: str, main_model: Any) -> Any:
    if main_model is None:
        return None

    if value == "<weak_model>":
        return getattr(main_model, "weak_model", None) or main_model

    if value == "<agent_model>":
        return getattr(main_model, "agent_model", None) or main_model

    if value == "<model>":
        return main_model

    return None


def _apply_planner_reasoning_settings(
    model: Any,
    *,
    reasoning_effort: Any = None,
    thinking_tokens: Any = None,
) -> Any:
    """Clone ``model`` with isolated reasoning/thinking settings for ComputerCoder."""

    if model is None:
        return model

    original_extra_params = getattr(model, "extra_params", None) or {}
    extra_params = copy.deepcopy(original_extra_params)
    extra_body = dict(extra_params.get("extra_body") or {})
    name = str(getattr(model, "name", "") or "").lower()
    info = getattr(model, "info", None) or {}
    provider = str(info.get("litellm_provider", "") or "").lower()
    is_deepseek = "deepseek" in name or "deepseek" in provider

    effort_norm = (
        str(reasoning_effort).strip().lower()
        if reasoning_effort is not None and not isinstance(reasoning_effort, bool)
        else ("none" if reasoning_effort is False else None)
    )
    disable_reasoning = effort_norm in ("none", "off", "0", "false") or thinking_tokens in (0, "0")

    if disable_reasoning:
        extra_params.pop("reasoning_effort", None)
        extra_params.pop("thinking", None)
        extra_body.pop("reasoning_effort", None)
        extra_body.pop("thinking", None)
        extra_body.pop("reasoning", None)

        if is_deepseek:
            extra_body["thinking"] = {"type": "disabled"}
    else:
        if effort_norm:
            if name.startswith("openrouter/"):
                extra_body["reasoning"] = {"effort": effort_norm}
            else:
                extra_body["reasoning_effort"] = effort_norm

        if thinking_tokens is not None:
            parse_tokens = getattr(model, "parse_token_value", None)
            num_tokens = (
                parse_tokens(thinking_tokens) if callable(parse_tokens) else int(thinking_tokens)
            )

            if num_tokens > 0:
                if name.startswith("openrouter/"):
                    extra_body["reasoning"] = {"max_tokens": num_tokens}
                else:
                    extra_body["thinking"] = {
                        "type": "enabled",
                        "budget_tokens": num_tokens,
                    }

    if extra_body:
        extra_params["extra_body"] = extra_body
    else:
        extra_params.pop("extra_body", None)

    defaults = getattr(model, "model_config_defaults", None)

    if isinstance(defaults, Mapping):
        for key in ("helpers.format_reasoning", "helpers.format_thinking"):
            formatter = nested.getter(defaults, key)

            if callable(formatter):
                try:
                    formatter(extra_params)
                except Exception:
                    pass

    extra_params_changed = extra_params != original_extra_params
    use_temperature_changed = getattr(model, "use_temperature", None) is not False

    if not extra_params_changed and not use_temperature_changed:
        return model

    cloned = copy.copy(model)

    if extra_params_changed:
        cloned.extra_params = extra_params

    cloned.use_temperature = False

    return cloned


def _model_supports_vision(model: Any) -> bool:
    info = getattr(model, "info", None)

    if isinstance(info, Mapping) and supports_media(dict(info), "image"):
        return True

    return bool(getattr(model, "supports_vision", False))


def _positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default

    return parsed if parsed > 0 else default


def _non_negative_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default

    return parsed if parsed >= 0 else default


def _non_negative_float(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default

    return parsed if parsed >= 0 else default


def _bool_value(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value

    if isinstance(value, (int, float)):
        return bool(value)

    if value is None:
        return default

    text = str(value).strip().lower()

    if text in {"1", "true", "yes", "on", "enable", "enabled"}:
        return True

    if text in {"0", "false", "no", "off", "disable", "disabled", ""}:
        return False

    return default


def _positive_float(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default

    return parsed if parsed > 0 else default


def _first_alias(source: Any, *aliases: str, default: Any = None) -> Any:
    return nested.first_present(source, list(aliases), default)
