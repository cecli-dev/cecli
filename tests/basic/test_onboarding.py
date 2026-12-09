import argparse
import base64
import hashlib
import os
from unittest.mock import AsyncMock, MagicMock, patch

import requests

from cecli.onboarding import (
    check_openrouter_tier,
    exchange_code_for_key,
    find_available_port,
    generate_pkce_codes,
    offer_openrouter_oauth,
    persisted_default_model,
    select_default_model,
    try_to_select_default_model,
    wait_for_configured_model,
)


class DummyIO:
    def tool_output(self, *args, **kwargs):
        pass

    def tool_warning(self, *args, **kwargs):
        pass

    def tool_error(self, *args, **kwargs):
        pass

    def confirm_ask(self, *args, **kwargs):
        return False  # Default to no confirmation

    def offer_url(self, *args, **kwargs):
        pass


class TestOnboarding:
    @patch("requests.get")
    def test_check_openrouter_tier_free(self, mock_get):
        """Test check_openrouter_tier identifies free tier."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"data": {"is_free_tier": True}}
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response
        assert check_openrouter_tier("fake_key")
        mock_get.assert_called_once_with(
            "https://openrouter.ai/api/v1/auth/key",
            headers={"Authorization": "Bearer fake_key"},
            timeout=5,
        )

    @patch("requests.get")
    def test_check_openrouter_tier_paid(self, mock_get):
        """Test check_openrouter_tier identifies paid tier."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"data": {"is_free_tier": False}}
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response
        assert not check_openrouter_tier("fake_key")

    @patch("requests.get")
    def test_check_openrouter_tier_api_error(self, mock_get):
        """Test check_openrouter_tier defaults to free on API error."""
        mock_get.side_effect = requests.exceptions.RequestException("API Error")
        assert check_openrouter_tier("fake_key")

    @patch("requests.get")
    def test_check_openrouter_tier_missing_key(self, mock_get):
        """Test check_openrouter_tier defaults to free if key is missing in response."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"data": {}}  # Missing 'is_free_tier'
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response
        assert check_openrouter_tier("fake_key")

    @patch("cecli.onboarding.check_openrouter_tier")
    @patch.dict(os.environ, {}, clear=True)
    def test_try_select_default_model_no_keys(self, mock_check_tier):
        """Test no model is selected when no keys are present."""
        assert try_to_select_default_model() is None
        mock_check_tier.assert_not_called()

    @patch("cecli.onboarding.check_openrouter_tier", return_value=True)  # Assume free tier
    @patch.dict(os.environ, {"OPENROUTER_API_KEY": "or_key"}, clear=True)
    def test_try_select_default_model_openrouter_free(self, mock_check_tier):
        """Test OpenRouter free model selection."""
        assert try_to_select_default_model() == "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free"
        mock_check_tier.assert_called_once_with("or_key")

    @patch("cecli.onboarding.check_openrouter_tier", return_value=False)  # Assume paid tier
    @patch.dict(os.environ, {"OPENROUTER_API_KEY": "or_key"}, clear=True)
    def test_try_select_default_model_openrouter_paid(self, mock_check_tier):
        """Test OpenRouter paid model selection."""
        assert try_to_select_default_model() == "openrouter/anthropic/claude-sonnet-5"
        mock_check_tier.assert_called_once_with("or_key")

    @patch("cecli.onboarding.check_openrouter_tier")
    @patch.dict(os.environ, {"ANTHROPIC_API_KEY": "an_key"}, clear=True)
    def test_try_select_default_model_anthropic(self, mock_check_tier):
        """Test Anthropic model selection."""
        assert try_to_select_default_model() == "anthropic/claude-sonnet-5"
        mock_check_tier.assert_not_called()

    @patch("cecli.onboarding.check_openrouter_tier")
    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "ds_key"}, clear=True)
    def test_try_select_default_model_deepseek(self, mock_check_tier):
        """Test Deepseek model selection."""
        assert try_to_select_default_model() == "deepseek-v4-flash"
        mock_check_tier.assert_not_called()

    @patch("cecli.onboarding.check_openrouter_tier")
    @patch.dict(os.environ, {"OPENAI_API_KEY": "oa_key"}, clear=True)
    def test_try_select_default_model_openai(self, mock_check_tier):
        """Test OpenAI model selection."""
        assert try_to_select_default_model() == "gpt-5.6-luna"
        mock_check_tier.assert_not_called()

    @patch("cecli.onboarding.check_openrouter_tier")
    @patch.dict(os.environ, {"GEMINI_API_KEY": "gm_key"}, clear=True)
    def test_try_select_default_model_gemini(self, mock_check_tier):
        """Test Gemini model selection."""
        assert try_to_select_default_model() == "gemini/gemini-3.8-flash"
        mock_check_tier.assert_not_called()

    @patch("cecli.onboarding.check_openrouter_tier")
    @patch.dict(os.environ, {"VERTEXAI_PROJECT": "vx_proj"}, clear=True)
    def test_try_select_default_model_vertex(self, mock_check_tier):
        """Test Vertex AI model selection."""
        assert try_to_select_default_model() == "gemini/gemini-3.8-flash"
        mock_check_tier.assert_not_called()

    @patch("cecli.onboarding.check_openrouter_tier", return_value=False)  # Paid
    @patch.dict(
        os.environ,
        {"OPENROUTER_API_KEY": "or_key", "OPENAI_API_KEY": "oa_key"},
        clear=True,
    )
    def test_try_select_default_model_priority_openrouter(self, mock_check_tier):
        """Test OpenRouter key takes priority."""
        assert try_to_select_default_model() == "openrouter/anthropic/claude-sonnet-5"
        mock_check_tier.assert_called_once_with("or_key")

    @patch("cecli.onboarding.check_openrouter_tier")
    @patch.dict(
        os.environ,
        {"ANTHROPIC_API_KEY": "an_key", "OPENAI_API_KEY": "oa_key"},
        clear=True,
    )
    def test_try_select_default_model_priority_anthropic(self, mock_check_tier):
        """Test Anthropic key takes priority over OpenAI."""
        assert try_to_select_default_model() == "anthropic/claude-sonnet-5"
        mock_check_tier.assert_not_called()

    @patch("socketserver.TCPServer")
    def test_find_available_port_success(self, mock_tcp_server):
        """Test finding an available port."""
        # Simulate port 8484 being available
        mock_tcp_server.return_value.__enter__.return_value = None  # Allow context manager
        port = find_available_port(start_port=8484, end_port=8484)
        assert port == 8484
        mock_tcp_server.assert_called_once_with(("localhost", 8484), None)

    @patch("socketserver.TCPServer")
    def test_find_available_port_in_use(self, mock_tcp_server):
        """Test finding the next available port if the first is in use."""
        # Simulate port 8484 raising OSError, 8485 being available
        mock_tcp_server.side_effect = [OSError, MagicMock()]
        mock_tcp_server.return_value.__enter__.return_value = None  # Allow context manager
        port = find_available_port(start_port=8484, end_port=8485)
        assert port == 8485
        assert mock_tcp_server.call_count == 2
        mock_tcp_server.assert_any_call(("localhost", 8484), None)
        mock_tcp_server.assert_any_call(("localhost", 8485), None)

    @patch("socketserver.TCPServer", side_effect=OSError)
    def test_find_available_port_none_available(self, mock_tcp_server):
        """Test returning None if no ports are available in the range."""
        port = find_available_port(start_port=8484, end_port=8485)
        assert port is None
        assert mock_tcp_server.call_count == 2  # Tried 8484 and 8485

    def test_generate_pkce_codes(self):
        """Test PKCE code generation."""
        verifier, challenge = generate_pkce_codes()
        assert isinstance(verifier, str)
        assert isinstance(challenge, str)
        assert len(verifier) > 40  # Check reasonable length
        assert len(challenge) > 40
        # Verify the challenge is the SHA256 hash of the verifier, base64 encoded
        hasher = hashlib.sha256()
        hasher.update(verifier.encode("utf-8"))
        expected_challenge = base64.urlsafe_b64encode(hasher.digest()).rstrip(b"=").decode("utf-8")
        assert challenge == expected_challenge

    @patch("requests.post")
    def test_exchange_code_for_key_success(self, mock_post):
        """Test successful code exchange for API key."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"key": "test_api_key"}
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response
        io_mock = DummyIO()

        api_key = exchange_code_for_key("auth_code", "verifier", io_mock)

        assert api_key == "test_api_key"
        mock_post.assert_called_once_with(
            "https://openrouter.ai/api/v1/auth/keys",
            headers={"Content-Type": "application/json"},
            json={
                "code": "auth_code",
                "code_verifier": "verifier",
                "code_challenge_method": "S256",
            },
            timeout=30,
        )

    @patch("requests.post")
    def test_exchange_code_for_key_missing_key(self, mock_post):
        """Test code exchange when 'key' is missing in response."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"other_data": "value"}  # Missing 'key'
        mock_response.raise_for_status.return_value = None
        mock_response.text = '{"other_data": "value"}'
        mock_post.return_value = mock_response
        io_mock = DummyIO()
        io_mock.tool_error = MagicMock()  # Track error output

        api_key = exchange_code_for_key("auth_code", "verifier", io_mock)

        assert api_key is None
        io_mock.tool_error.assert_any_call("Error: 'key' not found in OpenRouter response.")
        io_mock.tool_error.assert_any_call('Response: {"other_data": "value"}')

    @patch("requests.post")
    def test_exchange_code_for_key_http_error(self, mock_post):
        """Test code exchange with HTTP error."""
        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.reason = "Bad Request"
        mock_response.text = '{"error": "invalid_code"}'
        http_error = requests.exceptions.HTTPError(response=mock_response)
        mock_post.side_effect = http_error
        io_mock = DummyIO()
        io_mock.tool_error = MagicMock()

        api_key = exchange_code_for_key("auth_code", "verifier", io_mock)

        assert api_key is None
        io_mock.tool_error.assert_any_call(
            "Error exchanging code for OpenRouter key: 400 Bad Request"
        )
        io_mock.tool_error.assert_any_call('Response: {"error": "invalid_code"}')

    @patch("requests.post")
    def test_exchange_code_for_key_timeout(self, mock_post):
        """Test code exchange with timeout."""
        mock_post.side_effect = requests.exceptions.Timeout("Timeout")
        io_mock = DummyIO()
        io_mock.tool_error = MagicMock()

        api_key = exchange_code_for_key("auth_code", "verifier", io_mock)

        assert api_key is None
        io_mock.tool_error.assert_called_once_with(
            "Error: Request to OpenRouter timed out during code exchange."
        )

    @patch("requests.post")
    def test_exchange_code_for_key_request_exception(self, mock_post):
        """Test code exchange with general request exception."""
        req_exception = requests.exceptions.RequestException("Network Error")
        mock_post.side_effect = req_exception
        io_mock = DummyIO()
        io_mock.tool_error = MagicMock()

        api_key = exchange_code_for_key("auth_code", "verifier", io_mock)

        assert api_key is None
        io_mock.tool_error.assert_called_once_with(
            f"Error exchanging code for OpenRouter key: {req_exception}"
        )

    # --- Tests for select_default_model ---

    @patch("cecli.onboarding.try_to_select_default_model", return_value="gpt-4o")
    @patch("cecli.onboarding.offer_openrouter_oauth")
    async def test_select_default_model_already_specified(self, mock_offer_oauth, mock_try_select):
        """Test select_default_model returns args.model if provided."""
        args = argparse.Namespace(model="specific-model")
        io_mock = DummyIO()
        selected_model = await select_default_model(args, io_mock)
        assert selected_model == "specific-model"
        mock_try_select.assert_not_called()
        mock_offer_oauth.assert_not_called()

    @patch("cecli.onboarding.try_to_select_default_model", return_value="gpt-4o")
    @patch("cecli.onboarding.offer_openrouter_oauth")
    async def test_select_default_model_found_via_env(self, mock_offer_oauth, mock_try_select):
        """Test select_default_model returns model found by try_to_select."""
        args = argparse.Namespace(model=None)  # No model specified
        io_mock = DummyIO()
        io_mock.tool_warning = MagicMock()  # Track warnings

        selected_model = await select_default_model(args, io_mock)

        assert selected_model == "gpt-4o"
        mock_try_select.assert_called_once()
        io_mock.tool_warning.assert_called_once_with(
            "Using gpt-4o model with API key from environment."
        )
        mock_offer_oauth.assert_not_called()

    async def test_select_default_model_no_keys_onboarding_fail(self, mocker):
        """Test select_default_model falls back to onboarding, which returns no model."""
        mock_onboarding = mocker.patch(
            "cecli.helpers.onboarding.run_onboarding", new=AsyncMock(return_value=None)
        )
        mock_try_select = mocker.patch(
            "cecli.onboarding.try_to_select_default_model", side_effect=[None]
        )
        args = argparse.Namespace(model=None)
        io_mock = DummyIO()
        io_mock.tool_warning = MagicMock()
        io_mock.offer_url = AsyncMock()

        selected_model = await select_default_model(args, io_mock)

        assert selected_model is None
        assert mock_try_select.call_count == 1
        mock_onboarding.assert_called_once_with(io_mock)
        io_mock.tool_warning.assert_called_once_with(
            "No LLM model was specified and no API keys were provided."
        )
        io_mock.offer_url.assert_called_once()  # Should offer docs URL

    async def test_select_default_model_no_keys_onboarding_success(self, mocker):
        """Test select_default_model returns the model chosen by onboarding."""
        mock_onboarding = mocker.patch(
            "cecli.helpers.onboarding.run_onboarding",
            new=AsyncMock(return_value="openrouter/deepseek/deepseek-r1:free"),
        )
        mock_try_select = mocker.patch(
            "cecli.onboarding.try_to_select_default_model", side_effect=[None]
        )
        args = argparse.Namespace(model=None)
        io_mock = DummyIO()
        io_mock.tool_warning = MagicMock()
        io_mock.offer_url = AsyncMock()

        selected_model = await select_default_model(args, io_mock)

        assert selected_model == "openrouter/deepseek/deepseek-r1:free"
        assert mock_try_select.call_count == 1
        mock_onboarding.assert_called_once_with(io_mock)
        io_mock.tool_warning.assert_called_once_with(
            "No LLM model was specified and no API keys were provided."
        )
        io_mock.offer_url.assert_not_called()

    async def test_select_default_model_configure_provider_forces_onboarding(self, mocker):
        """--configure-provider forces onboarding even when args.model is set."""
        mock_onboarding = mocker.patch(
            "cecli.helpers.onboarding.run_onboarding",
            new=AsyncMock(return_value="openrouter/anthropic/claude-sonnet-5"),
        )
        mock_try_select = mocker.patch(
            "cecli.onboarding.try_to_select_default_model", side_effect=[None]
        )
        args = argparse.Namespace(model="already-set", configure_provider=True)
        io_mock = DummyIO()
        io_mock.tool_warning = MagicMock()

        selected_model = await select_default_model(args, io_mock)

        assert selected_model == "openrouter/anthropic/claude-sonnet-5"
        mock_onboarding.assert_called_once_with(io_mock)
        mock_try_select.assert_not_called()

    async def test_select_default_model_configure_provider_cancel_falls_back(self, mocker):
        """Cancelling the forced onboarding falls back to the configured model."""
        mock_onboarding = mocker.patch(
            "cecli.helpers.onboarding.run_onboarding", new=AsyncMock(return_value=None)
        )
        mock_try_select = mocker.patch(
            "cecli.onboarding.try_to_select_default_model", side_effect=[None]
        )
        args = argparse.Namespace(model="already-set", configure_provider=True)
        io_mock = DummyIO()
        io_mock.tool_warning = MagicMock()
        io_mock.offer_url = AsyncMock()

        selected_model = await select_default_model(args, io_mock)

        assert selected_model == "already-set"
        mock_onboarding.assert_called_once_with(io_mock)
        mock_try_select.assert_not_called()
        io_mock.offer_url.assert_not_called()

    async def test_select_default_model_configure_provider_missing_attr(self, mocker):
        """Namespaces without the configure_provider attribute keep legacy behavior."""
        mock_onboarding = mocker.patch(
            "cecli.helpers.onboarding.run_onboarding",
            new=AsyncMock(return_value="from-onboarding"),
        )
        mock_try_select = mocker.patch(
            "cecli.onboarding.try_to_select_default_model", side_effect=[None]
        )
        args = argparse.Namespace(model=None)
        io_mock = DummyIO()
        io_mock.tool_warning = MagicMock()

        selected_model = await select_default_model(args, io_mock)

        assert selected_model == "from-onboarding"
        assert mock_try_select.call_count == 1
        mock_onboarding.assert_called_once_with(io_mock)

    async def test_select_default_model_acp_waits_for_desktop_onboarding(self, mocker):
        """The desktop must not launch the TUI wizard or exit when no model is set."""
        mock_onboarding = mocker.patch(
            "cecli.helpers.onboarding.run_onboarding", new=AsyncMock(return_value=None)
        )
        mock_try_select = mocker.patch(
            "cecli.onboarding.try_to_select_default_model", side_effect=[None]
        )
        mock_wait = mocker.patch(
            "cecli.onboarding.wait_for_configured_model",
            new=AsyncMock(return_value="desktop/model"),
        )
        args = argparse.Namespace(
            model=None, acp=True, configure_provider=True, desktop_bridge=True
        )
        io_mock = DummyIO()
        io_mock.tool_warning = MagicMock()
        io_mock.offer_url = AsyncMock()

        selected_model = await select_default_model(args, io_mock)

        assert selected_model == "desktop/model"
        assert mock_try_select.call_count == 1
        mock_onboarding.assert_not_called()
        mock_wait.assert_called_once_with(io_mock)
        io_mock.offer_url.assert_not_called()

    async def test_select_default_model_headless_acp_skips_wizard(self, mocker):
        """A plain ACP client with no model exits cleanly instead of prompting."""
        mock_onboarding = mocker.patch(
            "cecli.helpers.onboarding.run_onboarding", new=AsyncMock(return_value=None)
        )
        mocker.patch("cecli.onboarding.try_to_select_default_model", side_effect=[None])
        mock_wait = mocker.patch("cecli.onboarding.wait_for_configured_model", new=AsyncMock())
        args = argparse.Namespace(model=None, acp=True, desktop_bridge=False)
        io_mock = DummyIO()
        io_mock.tool_warning = MagicMock()
        io_mock.offer_url = AsyncMock()

        assert await select_default_model(args, io_mock) is None
        mock_onboarding.assert_not_called()
        mock_wait.assert_not_called()
        io_mock.tool_warning.assert_called_once_with(
            "No LLM model was specified and no API keys were provided."
        )

    async def test_select_default_model_acp_keeps_environment_model(self, mocker):
        """An environment API key still picks the model before the ACP waiter runs."""
        mock_wait = mocker.patch("cecli.onboarding.wait_for_configured_model", new=AsyncMock())
        mocker.patch("cecli.onboarding.try_to_select_default_model", side_effect=["env/model"])
        args = argparse.Namespace(model=None, acp=True)
        io_mock = DummyIO()
        io_mock.tool_warning = MagicMock()

        assert await select_default_model(args, io_mock) == "env/model"
        mock_wait.assert_not_called()

    async def test_wait_for_configured_model_polls_until_persisted(self, mocker):
        """The ACP waiter returns the model the desktop wizard persisted."""
        mocker.patch(
            "cecli.onboarding.try_to_select_default_model",
            side_effect=[None, None, "desktop/model"],
        )
        mocker.patch("cecli.onboarding.persisted_default_model", return_value=None)
        mock_load = mocker.patch("cecli.onboarding.load_persisted_api_keys")
        io_mock = DummyIO()
        io_mock.tool_warning = MagicMock()
        io_mock.tool_output = MagicMock()

        model = await wait_for_configured_model(io_mock, poll_interval=0.01)

        assert model == "desktop/model"
        mock_load.assert_called_once()
        io_mock.tool_warning.assert_called_once()

    async def test_wait_for_configured_model_prefers_persisted(self, mocker):
        """A persisted model wins over one inferred from environment keys."""
        mocker.patch("cecli.onboarding.try_to_select_default_model", return_value="env/model")
        mocker.patch("cecli.onboarding.persisted_default_model", return_value="desktop/model")
        mock_load = mocker.patch("cecli.onboarding.load_persisted_api_keys")
        io_mock = DummyIO()
        io_mock.tool_warning = MagicMock()
        io_mock.tool_output = MagicMock()

        model = await wait_for_configured_model(io_mock, poll_interval=0.01)

        assert model == "desktop/model"
        mock_load.assert_called_once()

    async def test_wait_for_configured_model_times_out(self, mocker):
        """An explicit timeout stops a waiter that never sees a model."""
        mocker.patch("cecli.onboarding.persisted_default_model", return_value=None)
        mocker.patch("cecli.onboarding.try_to_select_default_model", return_value=None)
        io_mock = DummyIO()
        io_mock.tool_warning = MagicMock()

        model = await wait_for_configured_model(io_mock, poll_interval=0.01, timeout=0)

        assert model is None
        warning_texts = [call.args[0] for call in io_mock.tool_warning.call_args_list]
        assert any("Timed out" in text for text in warning_texts)

    def test_persisted_default_model_reads_global_conf(self, tmp_path, monkeypatch):
        """The wizard writes the chosen model to ``~/.cecli/conf.yml``."""
        home = tmp_path / "home"
        (home / ".cecli").mkdir(parents=True)
        (home / ".cecli" / "conf.yml").write_text("model: desktop/model\nagent: true\n")
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("CECLI_DESKTOP_GLOBAL_CONF", raising=False)

        assert persisted_default_model() == "desktop/model"

    def test_persisted_default_model_missing_file(self, tmp_path, monkeypatch):
        """A missing conf file simply means nothing is configured yet."""
        monkeypatch.setenv("HOME", str(tmp_path / "empty"))
        monkeypatch.delenv("CECLI_DESKTOP_GLOBAL_CONF", raising=False)

        assert persisted_default_model() is None

    def test_persisted_default_model_respects_global_conf_override(self, tmp_path, monkeypatch):
        """CECLI_DESKTOP_GLOBAL_CONF overrides the default global config path."""
        home = tmp_path / "home"
        (home / ".cecli").mkdir(parents=True)
        (home / ".cecli" / "conf.yml").write_text("model: home/model\n")
        override = tmp_path / "override.yml"
        override.write_text("model: override/model\n")
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("CECLI_DESKTOP_GLOBAL_CONF", str(override))

        assert persisted_default_model() == "override/model"

    def test_persist_default_model_round_trips_with_global_conf(self, tmp_path, monkeypatch):
        """The wizard and the ACP waiter agree on the overridden config path."""
        from cecli.helpers.onboarding import _persist_default_model

        override = tmp_path / "override.yml"
        monkeypatch.setenv("CECLI_DESKTOP_GLOBAL_CONF", str(override))

        _persist_default_model("desktop/model")

        assert persisted_default_model() == "desktop/model"

    # --- Tests for offer_openrouter_oauth ---
    @patch("cecli.onboarding.start_openrouter_oauth_flow", return_value="new_or_key")
    @patch.dict(os.environ, {}, clear=True)  # Ensure no key exists initially
    async def test_offer_openrouter_oauth_confirm_yes_success(self, mock_start_oauth):
        """Test offer_openrouter_oauth when user confirms and OAuth succeeds."""
        io_mock = DummyIO()
        io_mock.confirm_ask = AsyncMock(return_value=True)  # User says yes

        result = await offer_openrouter_oauth(io_mock)

        assert result is not None
        io_mock.confirm_ask.assert_called_once()
        mock_start_oauth.assert_called_once_with(io_mock)
        assert os.environ.get("OPENROUTER_API_KEY") == "new_or_key"
        # Clean up env var
        del os.environ["OPENROUTER_API_KEY"]

    @patch("cecli.onboarding.start_openrouter_oauth_flow", return_value=None)  # OAuth fails
    @patch.dict(os.environ, {}, clear=True)
    async def test_offer_openrouter_oauth_confirm_yes_fail(self, mock_start_oauth):
        """Test offer_openrouter_oauth when user confirms but OAuth fails."""
        io_mock = DummyIO()
        io_mock.confirm_ask = AsyncMock(return_value=True)  # User says yes
        io_mock.tool_error = MagicMock()

        result = await offer_openrouter_oauth(io_mock)

        assert not result
        io_mock.confirm_ask.assert_called_once()
        mock_start_oauth.assert_called_once_with(io_mock)
        assert "OPENROUTER_API_KEY" not in os.environ
        io_mock.tool_error.assert_called_once_with(
            "OpenRouter authentication did not complete successfully."
        )

    @patch("cecli.onboarding.start_openrouter_oauth_flow")
    async def test_offer_openrouter_oauth_confirm_no(self, mock_start_oauth):
        """Test offer_openrouter_oauth when user declines."""
        io_mock = DummyIO()
        io_mock.confirm_ask = AsyncMock(return_value=False)  # User says no

        result = await offer_openrouter_oauth(io_mock)

        assert not result
        io_mock.confirm_ask.assert_called_once()
        mock_start_oauth.assert_not_called()

    # --- More complex test for start_openrouter_oauth_flow (simplified) ---
    # This test focuses on the successful path, mocking heavily
