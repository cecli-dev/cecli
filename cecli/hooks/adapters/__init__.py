"""Adapters for consuming command hooks from external agent harnesses."""

from .anthropic import ANTHROPIC_EVENT_MAP, AnthropicCommandHook

__all__ = [
    "ANTHROPIC_EVENT_MAP",
    "AnthropicCommandHook",
]
