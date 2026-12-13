"""Hooks module for extending cecli functionality."""

from .anthropic import ANTHROPIC_EVENT_MAP, AnthropicCommandHook
from .base import BaseHook, CommandHook
from .helpers import HookHelpers
from .integration import HookIntegration
from .manager import HookManager
from .registry import HookRegistry
from .service import HookService
from .types import METADATA_TEMPLATES, HookType

__all__ = [
    "AnthropicCommandHook",
    "BaseHook",
    "CommandHook",
    "ANTHROPIC_EVENT_MAP",
    "HookHelpers",
    "HookIntegration",
    "HookManager",
    "HookRegistry",
    "HookService",
    "HookType",
    "METADATA_TEMPLATES",
]
