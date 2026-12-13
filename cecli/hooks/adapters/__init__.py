"""Adapters for consuming command hooks from external agent harnesses."""

from .anthropic import (
    ANTHROPIC_EVENT_MAP,
    AnthropicCommandHook,
    is_anthropic_config,
    parse_anthropic_config,
)

__all__ = [
    "ANTHROPIC_EVENT_MAP",
    "AnthropicCommandHook",
    "is_anthropic_config",
    "parse_anthropic_config",
]
