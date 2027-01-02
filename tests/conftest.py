import pytest

from cecli.helpers.agents.service import AgentService
from cecli.helpers.model_config.registry import clear_default_registry
from cecli.models import Model


@pytest.fixture(autouse=True)
def _clear_agent_service_state():
    """Reset AgentService class-level state between tests."""

    AgentService._instances = {}
    AgentService._primary_agent_uuid = None
    AgentService._uuid_coder_map.clear()
    yield
    AgentService._instances = {}
    AgentService._primary_agent_uuid = None
    AgentService._uuid_coder_map.clear()


# Model Fixtures
@pytest.fixture(autouse=True)
def _clear_model_config_default_registry():
    """Reset the per-model default registry between tests."""
    clear_default_registry()


# Model Fixtures
@pytest.fixture
def gpt35_model():
    """Common GPT-3.5-turbo model fixture used across test files."""
    return Model("gpt-3.5-turbo")


@pytest.fixture
def gpt4_model():
    """Common GPT-4 model fixture for tests requiring GPT-4."""
    return Model("gpt-4")


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """Point the platform home directory at a temporary folder.

    ``Path.home()`` reads ``HOME`` on POSIX but ``USERPROFILE`` on Windows, so a
    test that only patches ``HOME`` silently keeps the real home on Windows CI.
    """

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    return home


# from pyinstrument import Profiler

# @pytest.fixture(autouse=True, scope="session")
# def profile_suite():
#     profiler = Profiler()
#     profiler.start()
#
#     yield  # The entire test suite runs here
#
#     profiler.stop()
#
#     # Save the interactive HTML report
#     output_html_path = "pytest_profile.html"
#     with open(output_html_path, "w", encoding="utf-8") as f:
#         f.write(profiler.output_html())
#
#     print(f"\n[Pyinstrument] Flame graph saved to: {output_html_path}")
