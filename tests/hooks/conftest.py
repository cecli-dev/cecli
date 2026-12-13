"""Shared fixtures for Anthropic JSON hooks tests.

The mock coder carries only the attributes AnthropicCommandHook.execute()
and HookRegistry actually read (uuid, root, primary_root, verbose, io,
parent_uuid, reflected_message), so tests never touch a real Coder.
"""

import json
import sys
from pathlib import Path

import pytest

from cecli.helpers.conversation import ConversationService, MessageTag
from cecli.hooks import HookManager, HookRegistry

FIXTURES_DIR = Path(__file__).parent / "fixtures"


class MockIO:
    def __init__(self):
        self.warnings = []
        self.errors = []

    def tool_warning(self, msg):
        self.warnings.append(msg)

    def tool_error(self, msg):
        self.errors.append(msg)


class MockCoder:
    def __init__(self, root=".", parent_uuid=""):
        self.uuid = "test-uuid-anthropic"
        self.root = root
        self.primary_root = root
        self.verbose = False
        self.parent_uuid = parent_uuid
        self.io = MockIO()
        self.reflected_message = None
        self.security_config = {}


@pytest.fixture
def mock_coder(tmp_path):
    """Coder with an isolated workspace root and a per-test UUID."""
    coder = MockCoder(root=str(tmp_path))
    coder.uuid = f"coder-{abs(hash(str(tmp_path))) % 10**8}"
    yield coder
    HookManager.destroy_instance(coder.uuid)
    HookRegistry.destroy_instance(coder.uuid)
    ConversationService.get_manager(coder).destroy_instance(coder.uuid)


@pytest.fixture
def registry(mock_coder):
    """HookRegistry bound to the mock coder; conversation state cleaned up after."""
    reg = HookRegistry(mock_coder)
    yield reg
    ConversationService.get_manager(mock_coder).clear_tag(MessageTag.CUR)


@pytest.fixture
def load_fixture():
    """Load a JSON fixture by name from tests/hooks/fixtures/."""

    def _load(name):
        with open(FIXTURES_DIR / name, "r", encoding="utf-8") as f:
            return json.load(f)

    return _load


@pytest.fixture
def python_cmd():
    """Python executable path usable in subprocess hook commands."""
    return sys.executable.replace("\\", "/")
