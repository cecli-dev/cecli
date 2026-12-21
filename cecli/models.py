import asyncio
import importlib.resources
import json
import os
import platform
import sys
import time
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Callable, Optional, Union
from uuid import uuid4 as generate_unique_id

import yaml

from cecli import __version__, utils
from cecli.decoding import safe_open
from cecli.dump import dump
from cecli.exceptions import LiteLLMExceptions
from cecli.helpers import coroutines, nested
from cecli.helpers.file_searcher import (
    generate_search_path_list,
    handle_core_files,
)
from cecli.helpers.model_config import get_default_config
from cecli.helpers.model_config.registry import register_default
from cecli.helpers.model_config.utils import get_entry_from_raw
from cecli.helpers.model_providers import ModelProviderManager
from cecli.helpers.nested import deep_merge
from cecli.helpers.requests import model_request_parser
from cecli.helpers.streaming import (
    extract_stream_delta_content,
    extract_stream_delta_reasoning,
)
from cecli.llm import litellm
from cecli.sendchat import sanity_check_messages
from cecli.utils import check_pip_install_extra

GLOBAL_ID = str(generate_unique_id())
RETRY_TIMEOUT = 60
COPY_PASTE_PREFIX = "cp:"
request_timeout = 600
DEFAULT_MODEL_NAME = "gpt-4o"
ANTHROPIC_BETA_HEADER = "prompt-caching-2024-07-31,pdfs-2024-09-25"
OPENAI_MODELS = """
o1
o1-preview
o1-mini
o3-mini
gpt-4
gpt-4o
gpt-4o-2024-05-13
gpt-4-turbo-preview
gpt-4-0314
gpt-4-0613
gpt-4-32k
gpt-4-32k-0314
gpt-4-32k-0613
gpt-4-turbo
gpt-4-turbo-2024-04-09
gpt-4-1106-preview
gpt-4-0125-preview
gpt-4-vision-preview
gpt-4-1106-vision-preview
gpt-4o-mini
gpt-4o-mini-2024-07-18
gpt-3.5-turbo
gpt-3.5-turbo-0301
gpt-3.5-turbo-0613
gpt-3.5-turbo-1106
gpt-3.5-turbo-0125
gpt-3.5-turbo-16k
gpt-3.5-turbo-16k-0613
"""
OPENAI_MODELS = [ln.strip() for ln in OPENAI_MODELS.splitlines() if ln.strip()]
ANTHROPIC_MODELS = """
claude-2
claude-2.1
claude-3-haiku-20240307
claude-3-5-haiku-20241022
claude-3-opus-20240229
claude-3-sonnet-20240229
claude-3-5-sonnet-20240620
claude-3-5-sonnet-20241022
claude-sonnet-4-20250514
claude-opus-4-20250514
"""
ANTHROPIC_MODELS = [ln.strip() for ln in ANTHROPIC_MODELS.splitlines() if ln.strip()]
MODEL_ALIASES = {
    "sonnet": "anthropic/claude-sonnet-4-20250514",
    "haiku": "claude-3-5-haiku-20241022",
    "opus": "claude-opus-4-20250514",
    "4": "gpt-4-0613",
    "4o": "gpt-4o",
    "4-turbo": "gpt-4-1106-preview",
    "35turbo": "gpt-3.5-turbo",
    "35-turbo": "gpt-3.5-turbo",
    "3": "gpt-3.5-turbo",
    "deepseek": "deepseek/deepseek-chat",
    "flash": "gemini/gemini-2.5-flash",
    "flash-lite": "gemini/gemini-2.5-flash-lite",
    "quasar": "openrouter/openrouter/quasar-alpha",
    "r1": "deepseek/deepseek-reasoner",
    "gemini-2.5-pro": "gemini/gemini-2.5-pro",
    "gemini-3-pro-preview": "gemini/gemini-3-pro-preview",
    "gemini": "gemini/gemini-3-pro-preview",
    "gemini-exp": "gemini/gemini-2.5-pro-exp-03-25",
    "grok3": "xai/grok-3-beta",
    "optimus": "openrouter/openrouter/optimus-alpha",
}

# Provider implied by bare (unprefixed) model names, used when neither the
# name prefix nor the metadata record yields a provider.
_MODEL_NAME_DEFAULT_PROVIDER = {name.lower(): "openai" for name in OPENAI_MODELS}
_MODEL_NAME_DEFAULT_PROVIDER.update({name.lower(): "anthropic" for name in ANTHROPIC_MODELS})


@dataclass
class ModelSettings:
    name: str
    edit_format: str = "diff"
    weak_model_name: Optional[str] = None
    agent_model_name: Optional[str] = None
    use_repo_map: bool = False
    send_undo_reply: bool = False
    lazy: bool = False
    overeager: bool = False
    reminder: str = "user"
    examples_as_sys_msg: bool = False
    extra_params: Optional[dict] = None
    cache_control: bool = False
    caches_by_default: bool = False
    uses_messages_api: bool = False
    use_system_prompt: bool = True
    use_temperature: Union[bool, float] = True
    streaming: bool = True
    editor_model_name: Optional[str] = None
    editor_edit_format: Optional[str] = None
    reasoning_tag: Optional[str] = None
    remove_reasoning: Optional[str] = None
    system_prompt_prefix: Optional[str] = None
    accepts_settings: Optional[list] = None
    retries: Optional[dict] = None
    retry_backoff_factor: float = 1.5
    retry_on_unavailable: bool = True
    retry_on_forbidden: bool = False
    retry_on_unauthorized: bool = False
    retry_timeout: float = 30
    request_timeout: int = request_timeout
    debug: bool = False


MODEL_SETTINGS = []
with importlib.resources.open_text("cecli.resources", "model-settings.yml") as f:
    model_settings_list = yaml.safe_load(f)
    for model_settings_dict in model_settings_list:
        MODEL_SETTINGS.append(ModelSettings(**model_settings_dict))


class ModelInfoManager:
    CACHE_TTL = 60 * 60 * 24

    def __init__(self):
        self.cache_dir = handle_core_files(Path.home() / ".cecli" / "caches")
        self.cache_file = self.cache_dir / "model_prices_and_context_window.json"
        self.content = None
        self._raw_content = None
        self.local_model_metadata = {}
        self.metadata_files = []
        self.verify_ssl = True
        self._cache_loaded = False
        self.provider_manager = ModelProviderManager()
        self.openai_provider_manager = self.provider_manager

    def set_verify_ssl(self, verify_ssl):
        self.verify_ssl = verify_ssl
        self.provider_manager.set_verify_ssl(verify_ssl)

    def _load_cache(self):
        if self._cache_loaded:
            return
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            if self.cache_file.exists():
                cache_age = time.time() - self.cache_file.stat().st_mtime
                if cache_age < self.CACHE_TTL:
                    try:
                        self._raw_content = self.cache_file.read_text()
                    except json.JSONDecodeError:
                        self._raw_content = None
        except OSError:
            pass
        self._cache_loaded = True

    def _get_entry_from_raw(self, key):
        """Parse a single model entry from raw JSON string without loading the entire dict."""
        return get_entry_from_raw(self._raw_content, key)

    def get_model_from_cached_json_db(self, model):
        data = self.local_model_metadata.get(model)
        if data:
            return data
        self._load_cache()
        if not self._raw_content:
            return dict()
        info = self._get_entry_from_raw(model)
        if info:
            return info
        pieces = model.split("/")
        if len(pieces) == 2:
            info = self._get_entry_from_raw(pieces[1])
            if info and info.get("litellm_provider") == pieces[0]:
                return info
        return dict()

    def get_raw_metadata(self):
        """Return the cached raw model metadata JSON string, or ``None``.

        The model config pipeline consumes this raw string directly so the
        metadata file is only ever held in memory once (no duplicate storage).
        """
        self._load_cache()
        return self._raw_content

    def get_metadata_sources(self):
        """Return the metadata sources the model config pipeline should scan.

        Prefers the model metadata files loaded via ``register_litellm_models``
        (later files win, so user-supplied files override the bundled
        resource), then the cached raw metadata string, else ``None`` so the
        pipeline falls back to its bundled resource.
        """
        if self.metadata_files:
            return list(self.metadata_files)

        self._load_cache()
        return self._raw_content

    def get_model_info(self, model):
        cached_info = self.get_model_from_cached_json_db(model)
        if cached_info:
            return cached_info
        litellm_info = None
        if litellm._lazy_module or not cached_info:
            try:
                litellm_info = litellm.get_model_info(model)
            except Exception as ex:
                if "model_prices_and_context_window.json" not in str(ex):
                    print(str(ex))
        provider_info = self._resolve_via_provider(model, cached_info)
        if provider_info:
            return provider_info
        if litellm_info:
            return litellm_info
        if not cached_info and model.startswith("openai/"):
            stripped = model[7:]
            if stripped:
                return self.get_model_info(stripped)
        return cached_info

    def _resolve_via_provider(self, model, cached_info):
        if cached_info:
            return None
        provider = model.split("/", 1)[0] if "/" in model else None
        if not self.provider_manager.supports_provider(provider):
            return None
        provider_info = self.provider_manager.get_model_info(model)
        if provider_info:
            self._record_dynamic_model(model, provider_info)
            return provider_info
        if provider == "openrouter":
            openrouter_info = self.fetch_openrouter_model_info(model)
            if openrouter_info:
                openrouter_info.setdefault("litellm_provider", "openrouter")
                self._record_dynamic_model(model, openrouter_info)
                return openrouter_info
        return None

    def _record_dynamic_model(self, model, info):
        self.local_model_metadata[model] = info
        self._ensure_model_settings_entry(model)

    def _ensure_model_settings_entry(self, model):
        if any(ms.name == model for ms in MODEL_SETTINGS):
            return
        MODEL_SETTINGS.append(ModelSettings(name=model))

    def fetch_openrouter_model_info(self, model):
        """
        Fetch model metadata from OpenRouter's public models endpoint.

        Expected model name: ``openrouter/<vendor>/<model>``.
        Returns a dict with keys: max_tokens, max_input_tokens, max_output_tokens,
        input_cost_per_token, output_cost_per_token.
        """
        manager = ModelProviderManager(
            {
                "openrouter": {
                    "api_base": "https://openrouter.ai/api/v1",
                    "models_url": "https://openrouter.ai/api/v1/models",
                    "requires_api_key": False,
                }
            }
        )
        manager.cache_dir = self.cache_dir
        manager.verify_ssl = self.verify_ssl

        info = manager.get_model_info(model)
        if info:
            info.setdefault("litellm_provider", "openrouter")
            return info

        return {}


model_info_manager = ModelInfoManager()


class ModelOverrides:
    """Class-level manager for model tag overrides (suffix-based model name resolution).

    Allows users to define model tag overrides like "model:suffix" that map to
    a base model name with specific configuration overrides.

    State is stored at the class level so it can be loaded once (e.g. from a YAML file
    in the entry point) and automatically applied when Model is instantiated.
    """

    _overrides: dict = {}
    _defaults_overrides: dict = {}

    @classmethod
    def load_from_file(cls, git_root, model_overrides_fname, io, verbose=False):
        """Load model tag overrides from a YAML file."""
        from pathlib import Path

        import yaml

        model_overrides_files = generate_search_path_list(
            ".cecli.model.overrides.yml", git_root, model_overrides_fname
        )
        overrides = {}
        files_loaded = []
        for fname in model_overrides_files:
            try:
                if Path(fname).exists():
                    with safe_open(fname, "r") as f:
                        content = yaml.safe_load(f)
                        if content:
                            for model_name, tags in content.items():
                                if model_name not in overrides:
                                    overrides[model_name] = {}
                                overrides[model_name].update(tags)
                            files_loaded.append(fname)
            except Exception as e:
                io.tool_error(f"Error loading model overrides from {fname}: {e}")
        if len(files_loaded) > 0 and verbose:
            io.tool_output("Loaded model overrides from:")
            for file_loaded in files_loaded:
                io.tool_output(f"  - {file_loaded}")
        if (
            model_overrides_fname
            and model_overrides_fname not in files_loaded
            and model_overrides_fname != ".cecli.model.overrides.yml"
        ):
            io.tool_warning(f"Model Overrides File Not Found: {model_overrides_fname}")
        cls._from_file_or_string(overrides)

    @classmethod
    def load_from_string(cls, model_overrides_str, io):
        """Load model tag overrides from a JSON/YAML string."""
        import json

        import yaml

        overrides = {}
        if not model_overrides_str:
            return
        try:
            try:
                content = json.loads(model_overrides_str)
            except json.JSONDecodeError:
                content = yaml.safe_load(model_overrides_str)
            if content and isinstance(content, dict):
                for model_name, tags in content.items():
                    if model_name not in overrides:
                        overrides[model_name] = {}
                    overrides[model_name].update(tags)
        except Exception as e:
            io.tool_error(f"Error parsing model overrides string: {e}")
            return
        cls._from_file_or_string(overrides)

    @classmethod
    def _from_file_or_string(cls, overrides):
        """Internal: process raw overrides dict into class-level state."""
        # Extract 'defaults' key for direct model name matching
        defaults_overrides = {}
        if "defaults" in overrides:
            defaults_overrides = overrides.pop("defaults")
            if not isinstance(defaults_overrides, dict):
                defaults_overrides = {}

        # Merge into class-level state
        for model_name, tags in overrides.items():
            if model_name not in cls._overrides:
                cls._overrides[model_name] = {}
            if isinstance(tags, dict):
                cls._overrides[model_name].update(tags)

        # Merge defaults
        for model_name, tags in defaults_overrides.items():
            if model_name not in cls._defaults_overrides:
                cls._defaults_overrides[model_name] = {}
            if isinstance(tags, dict):
                cls._defaults_overrides[model_name].update(tags)

    @classmethod
    def apply(cls, model_name):
        """Return (effective_model_name, override_kwargs) for a given model_name.

        If model_name ends with ":suffix" where suffix is configured for the
        prefix (everything before the last colon), we return the prefix model
        and the associated override dict. Otherwise we leave the name unchanged
        and return empty overrides.

        NOTE: COPY_PASTE_PREFIX handling is done by Model.__init__ before this
        method is called, so we only work with the clean model name here.
        """
        if not model_name:
            return model_name, {}

        # Try to find a matching override by checking all possible suffix matches.
        # We iterate from right to left splitting on colons to handle cases where
        # the base model name itself contains colons (e.g. "provider/model:tag:alias")
        parts = model_name.split(":")
        for i in range(len(parts) - 1, 0, -1):
            potential_base = ":".join(parts[:i])
            potential_suffix = ":".join(parts[i:])

            # Check if this base has the suffix configured
            if potential_base in cls._overrides:
                suffixes = cls._overrides[potential_base]
                if isinstance(suffixes, dict) and potential_suffix in suffixes:
                    cfg = suffixes[potential_suffix]
                    if isinstance(cfg, dict):
                        return potential_base, cfg.copy()

        # Check for direct match in defaults overrides
        if model_name in cls._defaults_overrides:
            cfg = cls._defaults_overrides[model_name]
            if isinstance(cfg, dict):
                return model_name, cfg.copy()

        # No match found
        return model_name, {}

    @classmethod
    def clear(cls):
        """Reset all model overrides."""
        cls._overrides = {}
        cls._defaults_overrides = {}


class Model(ModelSettings):
    def __init__(
        self,
        model,
        from_model=None,
        **kwargs,
    ):
        provided_model = model or ""
        if isinstance(provided_model, Model):
            provided_model = provided_model.name
        elif not isinstance(provided_model, str):
            provided_model = str(provided_model)

        io = kwargs.get("io", nested.getter(from_model, "io", None))
        verbose = kwargs.get("verbose", nested.getter(from_model, "verbose", False))
        override_kwargs = kwargs.get("override_kwargs", None)
        retries = kwargs.get("retries", nested.getter(from_model, "retries", None))
        debug = kwargs.get("debug", nested.getter(from_model, "debug", False))
        role = kwargs.pop("role", None) or nested.getter(from_model, "role", "model")

        if kwargs.get("sub_models", True):
            agent_model = kwargs.get("agent_model", nested.getter(from_model, "agent_model", None))
            weak_model = kwargs.get("weak_model", nested.getter(from_model, "weak_model", None))
            editor_model = kwargs.get(
                "editor_model", nested.getter(from_model, "editor_model", None)
            )
            editor_edit_format = kwargs.get(
                "editor_edit_format",
                nested.getter(from_model, "editor_edit_format", None),
            )
        else:
            agent_model = kwargs.get("agent_model", None)
            weak_model = kwargs.get("weak_model", None)
            editor_model = kwargs.get("editor_model", None)
            editor_edit_format = kwargs.get("editor_edit_format", None)

        self.io = io
        self.verbose = verbose
        self.override_kwargs = override_kwargs or {}
        self._default_reasoning_effort = None
        self._default_thinking_budget = None
        self.role = role
        self.fallback_state = {
            "chain": None,
            "active": 0,
            "benched_until": {},
            "key_tried": {},
        }
        self.copy_paste_mode = False
        self.copy_paste_transport = "api"
        if provided_model.startswith(COPY_PASTE_PREFIX):
            model = provided_model.removeprefix(COPY_PASTE_PREFIX)
            self.enable_copy_paste_mode(transport="clipboard")
        else:
            model = provided_model
        model = MODEL_ALIASES.get(model, model)

        # Resolve model tag overrides (suffix-based model name resolution)
        resolved_model, resolved_overrides = ModelOverrides.apply(model)

        if resolved_overrides:
            model = resolved_model
            merged = resolved_overrides.copy()

            if override_kwargs:
                merged.update(override_kwargs)

            override_kwargs = merged
            self.override_kwargs = override_kwargs

        self.name = model
        self.max_chat_history_tokens = 1024
        self.weak_model = None
        self.editor_model = None
        self.agent_model = None
        self.extra_model_settings = next(
            (ms for ms in MODEL_SETTINGS if ms.name == "cecli/extra_params"),
            None,
        )
        self.info = self.get_model_info(model)
        self.model_config_defaults = get_default_config(
            model, model_info_manager.get_metadata_sources()
        )
        # Fill any gaps in the model info from the metadata-derived defaults;
        # values already known (e.g. from litellm) win.
        self.info = {**self.model_config_defaults.get("llm", {}), **self.info}
        self.litellm_provider = (self.info.get("litellm_provider") or "").lower()
        res = self.validate_environment()
        self.missing_keys = res.get("missing_keys")
        self.keys_in_environment = res.get("keys_in_environment")
        max_input_tokens = self.info.get("max_input_tokens") or 0
        self.max_chat_history_tokens = min(max(max_input_tokens / 16, 1024), 8192)
        self.configure_model_settings(model)
        self._apply_provider_defaults()
        self._apply_reasoning_defaults()
        # Keep a `retries:` block from model settings unless an explicit value
        # was passed (main.py passes retries=None when --retries is unset).
        # Assigned before sub-models so their chains resolve the effective config.
        if retries is not None:
            self.retries = retries

        self.get_weak_model(weak_model)
        self.get_agent_model(agent_model)

        self.debug = debug

        if editor_model is False:
            self.editor_model_name = None
        else:
            self.get_editor_model(editor_model, editor_edit_format)
        if self.copy_paste_transport == "clipboard":
            self.streaming = False

    def get_model_info(self, model):
        return model_info_manager.get_model_info(model)

    def _copy_fields(self, source):
        """Helper to copy fields from a ModelSettings instance to self"""
        for field in fields(ModelSettings):
            val = getattr(source, field.name)
            setattr(self, field.name, val)
        if self.reasoning_tag is None and self.remove_reasoning is not None:
            self.reasoning_tag = self.remove_reasoning

    def configure_model_settings(self, model):
        exact_match = False
        for ms in MODEL_SETTINGS:
            if model == ms.name:
                self._copy_fields(ms)
                exact_match = True
                break
        if self.accepts_settings is None:
            self.accepts_settings = []
        model = model.lower()
        if not exact_match:
            self.apply_generic_model_settings(model)
        if (
            self.extra_model_settings
            and self.extra_model_settings.extra_params
            and self.extra_model_settings.name == "cecli/extra_params"
        ):
            if not self.extra_params:
                self.extra_params = {}
            for key, value in self.extra_model_settings.extra_params.items():
                if isinstance(value, dict) and isinstance(self.extra_params.get(key), dict):
                    self.extra_params[key] = {**self.extra_params[key], **value}
                else:
                    self.extra_params[key] = value
        if self.name.startswith("openrouter/"):
            if self.accepts_settings is None:
                self.accepts_settings = []
            if "thinking_tokens" not in self.accepts_settings:
                self.accepts_settings.append("thinking_tokens")
            if "reasoning_effort" not in self.accepts_settings:
                self.accepts_settings.append("reasoning_effort")
        # Apply metadata-derived defaults from the model config pipeline before
        # user-supplied override kwargs so explicit configuration wins. The llm
        # block was already merged into ``self.info`` (existing values win), so
        # only the api/agent defaults are applied here.
        pipeline_defaults = dict(self.model_config_defaults)
        # helpers carries callables (e.g. format_reasoning), not extra_params.
        pipeline_defaults.pop("helpers", None)
        self._apply_structured_kwargs(pipeline_defaults, self.name)

        if self.override_kwargs:
            self._apply_structured_kwargs(self.override_kwargs, model)

    def _apply_structured_kwargs(self, config, model_name):
        """Apply api/llm/agent override groups to info, extra_params and settings.

        Used for both the metadata-derived defaults (model config pipeline) and
        user-supplied override kwargs so both share the same application rules.
        """
        if not config:
            return

        if not self.extra_params:
            self.extra_params = {}

        valid_model_settings_fields = {f.name for f in fields(ModelSettings)}

        # Detect structured keys: api_settings, api, llm_settings, or llm keys
        # indicate the new format.
        has_structured_keys = any(
            k in config
            for k in (
                "api_settings",
                "api-settings",
                "llm_settings",
                "llm-settings",
                "api",
                "llm",
                "agent",
            )
        )

        for key, value in config.items():
            if key in ("agent", "model_settings", "model-settings"):
                if not isinstance(value, dict):
                    raise ValueError(
                        f"override_kwargs '{key}' must be a dict, got" f" {type(value)}"
                    )

                for setting_key, setting_value in value.items():
                    if setting_key not in valid_model_settings_fields:
                        raise ValueError(
                            f"Invalid model_settings key '{setting_key}'. Must"
                            f" be one of: {sorted(valid_model_settings_fields)}"
                        )

                    setattr(self, setting_key, setting_value)

            elif has_structured_keys and key in (
                "api",
                "api_settings",
                "api-settings",
            ):
                # api_settings: merge each sub-key into extra_params
                if not isinstance(value, dict):
                    raise ValueError(f"override_kwargs '{key}' must be a dict, got {type(value)}")

                for api_key, api_value in value.items():
                    if api_key == "reasoning_effort":
                        # Applied via set_reasoning_effort at init; remember the
                        # default so later (user-supplied) values win.
                        self._default_reasoning_effort = api_value
                        continue

                    if api_key == "thinking":
                        if isinstance(api_value, dict):
                            self._default_thinking_budget = api_value.get("budget_tokens")
                        else:
                            self._default_thinking_budget = api_value
                        continue

                    if isinstance(api_value, dict) and isinstance(
                        self.extra_params.get(api_key), dict
                    ):
                        self.extra_params[api_key] = {
                            **self.extra_params[api_key],
                            **api_value,
                        }
                    else:
                        self.extra_params[api_key] = api_value

            elif has_structured_keys and key in (
                "llm",
                "llm_settings",
                "llm-settings",
            ):
                # llm_settings: merge into self.info
                if not isinstance(value, dict):
                    raise ValueError(f"override_kwargs '{key}' must be a dict, got {type(value)}")

                self.info = {**self.info, **value}

                if getattr(litellm, "model_cost", None) is not None:
                    if not litellm.model_cost.get(model_name):
                        litellm.model_cost[model_name] = {}

                    litellm.model_cost[model_name].update(self.info)

            elif isinstance(value, dict) and isinstance(self.extra_params.get(key), dict):
                self.extra_params[key] = {**self.extra_params[key], **value}

            else:
                self.extra_params[key] = value

    def apply_generic_model_settings(self, model):
        if "/o3-mini" in model:
            self.edit_format = "diff"
            self.use_repo_map = True
            self.use_temperature = False
            self.system_prompt_prefix = "Formatting re-enabled. "
            if "reasoning_effort" not in self.accepts_settings:
                self.accepts_settings.append("reasoning_effort")
            return
        if "gpt-4.1-mini" in model:
            self.edit_format = "diff"
            self.use_repo_map = True
            self.reminder = "sys"
            self.examples_as_sys_msg = False
            return
        if "gpt-4.1" in model:
            self.edit_format = "diff"
            self.use_repo_map = True
            self.reminder = "sys"
            self.examples_as_sys_msg = False
            return
        last_segment = model.split("/")[-1]
        if last_segment in ("gpt-5", "gpt-5-2025-08-07") or "gpt-5.1" in model:
            self.use_temperature = False
            self.edit_format = "diff"
            if "reasoning_effort" not in self.accepts_settings:
                self.accepts_settings.append("reasoning_effort")
            return
        if "/o1-mini" in model:
            self.use_repo_map = True
            self.use_temperature = False
            self.use_system_prompt = False
            return
        if "/o1-preview" in model:
            self.edit_format = "diff"
            self.use_repo_map = True
            self.use_temperature = False
            self.use_system_prompt = False
            return
        if "/o1" in model:
            self.edit_format = "diff"
            self.use_repo_map = True
            self.use_temperature = False
            self.streaming = False
            self.system_prompt_prefix = "Formatting re-enabled. "
            if "reasoning_effort" not in self.accepts_settings:
                self.accepts_settings.append("reasoning_effort")
            return
        if "deepseek" in model and "v3" in model:
            self.edit_format = "diff"
            self.use_repo_map = True
            self.reminder = "sys"
            self.examples_as_sys_msg = True
            return
        if "deepseek" in model and ("r1" in model or "reasoning" in model):
            self.edit_format = "diff"
            self.use_repo_map = True
            self.examples_as_sys_msg = True
            self.use_temperature = False
            self.reasoning_tag = "think"
            return
        if ("llama3" in model or "llama-3" in model) and "70b" in model:
            self.edit_format = "diff"
            self.use_repo_map = True
            self.send_undo_reply = True
            self.examples_as_sys_msg = True
            return
        if "gpt-4-turbo" in model or "gpt-4-" in model and "-preview" in model:
            self.edit_format = "udiff"
            self.use_repo_map = True
            self.send_undo_reply = True
            return
        if "gpt-4" in model or "claude-3-opus" in model:
            self.edit_format = "diff"
            self.use_repo_map = True
            self.send_undo_reply = True
            return
        if "gpt-3.5" in model or "gpt-4" in model:
            self.reminder = "sys"
            return
        if "3-7-sonnet" in model:
            self.edit_format = "diff"
            self.use_repo_map = True
            self.examples_as_sys_msg = True
            self.reminder = "user"
            if "thinking_tokens" not in self.accepts_settings:
                self.accepts_settings.append("thinking_tokens")
            return
        if "3.5-sonnet" in model or "3-5-sonnet" in model:
            self.edit_format = "diff"
            self.use_repo_map = True
            self.examples_as_sys_msg = True
            self.reminder = "user"
            return
        if model.startswith("o1-") or "/o1-" in model:
            self.use_system_prompt = False
            self.use_temperature = False
            return
        if (
            "qwen" in model
            and "coder" in model
            and ("2.5" in model or "2-5" in model)
            and "32b" in model
        ):
            self.edit_format = "diff"
            self.editor_edit_format = "editor-diff"
            self.use_repo_map = True
            return
        if "qwq" in model and "32b" in model and "preview" not in model:
            self.edit_format = "diff"
            self.editor_edit_format = "editor-diff"
            self.use_repo_map = True
            self.reasoning_tag = "think"
            self.examples_as_sys_msg = True
            self.use_temperature = 0.6
            self.extra_params = dict(top_p=0.95)
            return
        if "qwen3" in model:
            self.edit_format = "diff"
            self.use_repo_map = True
            if "235b" in model:
                self.system_prompt_prefix = "/no_think"
                self.use_temperature = 0.7
                self.extra_params = {"top_p": 0.8, "top_k": 20, "min_p": 0.0}
            else:
                self.examples_as_sys_msg = True
                self.use_temperature = 0.6
                self.reasoning_tag = "think"
                self.extra_params = {"top_p": 0.95, "top_k": 20, "min_p": 0.0}
            return
        if self.edit_format == "diff":
            self.use_repo_map = True
            return

    def __str__(self):
        return self.name

    def enable_copy_paste_mode(self, *, transport="api"):
        self.copy_paste_mode = True
        self.copy_paste_transport = transport

    def get_weak_model(self, provided_model):
        if provided_model is False:
            self.weak_model = self
            self.weak_model_name = None
            return
        if self.copy_paste_transport == "clipboard":
            self.weak_model = self
            self.weak_model_name = None
            return
        if isinstance(provided_model, Model):
            self.weak_model = provided_model
            self.weak_model_name = provided_model.name
            return
        if provided_model:
            self.weak_model_name = provided_model
        if not self.weak_model_name:
            self.weak_model = self
            return
        if self.weak_model_name == self.name:
            self.weak_model = self
            return
        self.weak_model = Model(self.weak_model_name, from_model=self, sub_model=False, role="weak")

        return self.weak_model

    def get_agent_model(self, provided_model):
        if provided_model is False:
            self.agent_model = self
            self.agent_model_name = None
            return
        if self.copy_paste_transport == "clipboard":
            self.agent_model = self
            self.agent_model_name = None
            return
        if isinstance(provided_model, Model):
            self.agent_model = provided_model
            self.agent_model_name = provided_model.name
            return
        if provided_model:
            self.agent_model_name = provided_model
        if not self.agent_model_name:
            self.agent_model = self
            return
        if self.agent_model_name == self.name:
            self.agent_model = self
            return
        self.agent_model = Model(
            self.agent_model_name, from_model=self, sub_model=False, role="agent"
        )

        return self.agent_model

    def get_editor_model(self, provided_model, editor_edit_format):
        if self.copy_paste_transport == "clipboard":
            provided_model = False
            self.editor_model_name = self.name
            self.editor_model = self
        if isinstance(provided_model, Model):
            self.editor_model = provided_model
            self.editor_model_name = provided_model.name
        elif provided_model:
            self.editor_model_name = provided_model
        if editor_edit_format:
            self.editor_edit_format = editor_edit_format
        if not self.editor_model_name or self.editor_model_name == self.name:
            self.editor_model = self
        else:
            self.editor_model = Model(
                self.editor_model_name, from_model=self, sub_model=False, role="editor"
            )
        if not self.editor_edit_format:
            self.editor_edit_format = self.editor_model.edit_format
            if self.editor_edit_format in ("diff", "whole", "diff-fenced"):
                self.editor_edit_format = "editor-" + self.editor_edit_format
        return self.editor_model

    def commit_message_models(self):
        return [self.weak_model, self]

    def _ensure_extra_params_dict(self):
        if self.extra_params is None:
            self.extra_params = {}
        elif not isinstance(self.extra_params, dict):
            self.extra_params = dict(self.extra_params)

    def _apply_provider_defaults(self):
        provider = self._configured_provider()
        self.litellm_provider = provider or None
        if self.info.get("supports_stream") is False:
            self.streaming = False
        if not provider:
            return
        provider_config = model_info_manager.provider_manager.get_provider_config(provider)
        if not provider_config:
            return
        self._ensure_extra_params_dict()
        self.extra_params.setdefault("custom_llm_provider", provider)
        if provider_config.get("supports_stream") is False:
            self.streaming = False
        base_url = model_info_manager.provider_manager.get_provider_base_url(provider)
        if base_url:
            self.extra_params.setdefault("base_url", base_url)
        default_headers = provider_config.get("default_headers") or {}
        if default_headers:
            headers = self.extra_params.setdefault("extra_headers", {})
            for key, value in default_headers.items():
                headers.setdefault(key, value)
        provider_extra = provider_config.get("extra_params") or {}
        for key, value in provider_extra.items():
            if key not in self.extra_params:
                self.extra_params[key] = value

    def _apply_reasoning_defaults(self):
        """Apply the default thinking/reasoning configuration at init time.

        The model config pipeline's ``api`` block carries the reasoning effort
        and/or thinking budget the model uses; the config registry records the
        defaults so they initialize from the api block or an explicit user
        override.  ``override_kwargs`` applied later in
        ``_apply_structured_kwargs`` win over these defaults.
        """
        register_default(
            self.name,
            reasoning=self._default_reasoning_effort,
            thinking=self._default_thinking_budget,
        )

        if self._default_reasoning_effort is not None:
            self.set_reasoning_effort(self._default_reasoning_effort)

        if self._default_thinking_budget is not None:
            self.set_thinking_tokens(self._default_thinking_budget)

    def tokenizer(self, text):
        return litellm.encode(model=self.name, text=text)

    def token_count(self, messages):
        if isinstance(messages, dict):
            messages = [messages]
        if isinstance(messages, list):
            try:
                return litellm.token_counter(model=self.name, messages=messages)
            except Exception:
                pass
        if not self.tokenizer:
            return 0
        if isinstance(messages, str):
            msgs = messages
        else:
            msgs = json.dumps(messages)
        try:
            return len(self.tokenizer(msgs))
        except Exception as err:
            print(f"Unable to count tokens with tokenizer: {err}")
            return 0

    def token_count_for_image(self, fname):
        """
        Calculate the token cost for an image assuming high detail.
        The token cost is determined by the size of the image.
        :param fname: The filename of the image.
        :return: The token cost for the image.
        """
        import math

        width, height = self.get_image_size(fname)
        max_dimension = max(width, height)
        if max_dimension > 2048:
            scale_factor = 2048 / max_dimension
            width = int(width * scale_factor)
            height = int(height * scale_factor)
        min_dimension = min(width, height)
        scale_factor = 768 / min_dimension
        width = int(width * scale_factor)
        height = int(height * scale_factor)
        tiles_width = math.ceil(width / 512)
        tiles_height = math.ceil(height / 512)
        num_tiles = tiles_width * tiles_height
        token_cost = num_tiles * 170 + 85
        return token_cost

    def get_image_size(self, fname):
        """
        Retrieve the size of an image.
        :param fname: The filename of the image.
        :return: A tuple (width, height) representing the image size in pixels.
        """
        from PIL import Image

        with Image.open(fname) as img:
            return img.size

    def fast_validate_environment(self):
        """Fast path for common models. Avoids forcing litellm import."""
        model = self.name
        pieces = model.split("/")
        if len(pieces) > 1:
            provider = pieces[0]
        else:
            provider = None
        keymap = dict(
            openrouter="OPENROUTER_API_KEY",
            openai="OPENAI_API_KEY",
            deepseek="DEEPSEEK_API_KEY",
            gemini="GEMINI_API_KEY",
            anthropic="ANTHROPIC_API_KEY",
            groq="GROQ_API_KEY",
            fireworks_ai="FIREWORKS_API_KEY",
        )
        var = None
        if model in OPENAI_MODELS:
            var = "OPENAI_API_KEY"
        elif model in ANTHROPIC_MODELS:
            var = "ANTHROPIC_API_KEY"
        else:
            var = keymap.get(provider)
        if var and os.environ.get(var):
            return dict(keys_in_environment=[var], missing_keys=[])
        if not var and provider and model_info_manager.provider_manager.supports_provider(provider):
            provider_keys = model_info_manager.provider_manager.get_required_api_keys(provider)
            for env_var in provider_keys:
                if os.environ.get(env_var):
                    return dict(keys_in_environment=[env_var], missing_keys=[])

    def validate_environment(self):
        res = self.fast_validate_environment()
        if res:
            return res
        model = self.name
        res = litellm.validate_environment(model)
        if res["missing_keys"] and any(
            key in ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"] for key in res["missing_keys"]
        ):
            if model.startswith("bedrock/") or model.startswith("us.anthropic."):
                if os.environ.get("AWS_PROFILE"):
                    res["missing_keys"] = [
                        k
                        for k in res["missing_keys"]
                        if k not in ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"]
                    ]
                    if not res["missing_keys"]:
                        res["keys_in_environment"] = True
        if res["keys_in_environment"]:
            return res
        if res["missing_keys"]:
            return res
        provider = self.info.get("litellm_provider", "").lower()
        provider_config = model_info_manager.provider_manager.get_provider_config(provider)
        if provider_config:
            envs = provider_config.get("api_key_env", [])
            available = [env for env in envs if os.environ.get(env)]
            if available:
                return dict(keys_in_environment=available, missing_keys=[])
            if envs:
                return dict(keys_in_environment=False, missing_keys=envs)
        if provider == "cohere_chat":
            return validate_variables(["COHERE_API_KEY"])
        if provider == "gemini":
            return validate_variables(["GEMINI_API_KEY"])
        if provider == "groq":
            return validate_variables(["GROQ_API_KEY"])
        return res

    def get_repo_map_tokens(self):
        map_tokens = 1024
        max_inp_tokens = self.info.get("max_input_tokens")
        if max_inp_tokens:
            map_tokens = max_inp_tokens / 8
            map_tokens = min(map_tokens, 4096)
            map_tokens = max(map_tokens, 1024)
        return map_tokens

    def set_reasoning_effort(self, effort):
        """Set the reasoning effort parameter for models that support it.

        ``None`` or ``"none"`` clears any previously applied effort.  OpenRouter
        models and models using the responses mode configure the nested
        ``reasoning.effort`` field; everything else uses the flat
        ``reasoning_effort`` field.  A provider-specific formatter supplied by
        the model config pipeline (``helpers.format_reasoning``) then rewrites
        the effort onto the provider's own field (e.g. Gemini's
        ``thinking_level``).
        """
        register_default(self.name, reasoning=effort)

        if not self.extra_params:
            self.extra_params = {}

        extra_body = self.extra_params.setdefault("extra_body", {})

        if effort is None or effort == "none":
            # Unset any previously applied effort (flat and nested forms).
            extra_body.pop("reasoning_effort", None)
            reasoning = extra_body.get("reasoning")
            if (
                isinstance(reasoning, dict)
                and "effort" in reasoning
                and "max_tokens" not in reasoning
            ):
                extra_body.pop("reasoning", None)
        else:
            # Response mode comes from the model config pipeline's metadata-derived
            # llm block (litellm's own info can disagree, e.g. gpt-5).
            mode = nested.getter(self.model_config_defaults, "llm.mode") or self.info.get("mode")
            if self.name.startswith("openrouter/") or mode == "responses":
                # store/include for responses-mode reasoning are injected by the
                # model config pipeline (deep-merged into extra_body).
                extra_body["reasoning"] = {"effort": effort}
            else:
                extra_body["reasoning_effort"] = effort

        # Let the model config pipeline rewrite the generic reasoning shape
        # onto the provider-specific litellm param (noop by default).
        format_reasoning = nested.getter(self.model_config_defaults, "helpers.format_reasoning")
        if callable(format_reasoning):
            format_reasoning(self.extra_params)

    def get_reasoning_effort(self):
        """Get reasoning effort value if available"""
        effort = nested.getter(self.extra_params, "extra_body.reasoning.effort")
        if effort is not None:
            return effort
        effort = nested.getter(self.extra_params, "extra_body.reasoning_effort")
        if effort is not None:
            return effort
        effort = nested.getter(self.extra_params, "extra_body.thinking_level")
        if effort is not None:
            return effort
        # Top-level litellm param written by the pipeline's format_reasoning
        # helper (e.g. Gemini's reasoning_effort -> thinkingConfig).
        return nested.getter(self.extra_params, "reasoning_effort")

    def parse_token_value(self, value):
        """
        Parse a token value string into an integer.
        Accepts formats: 8096, "8k", "10.5k", "0.5M", "10K", etc.

        Args:
            value: String or int token value

        Returns:
            Integer token value
        """
        if isinstance(value, int):
            return value
        if not isinstance(value, str):
            return int(value)
        value = value.strip().upper()
        if value.endswith("K"):
            multiplier = 1024
            value = value[:-1]
        elif value.endswith("M"):
            multiplier = 1024 * 1024
            value = value[:-1]
        else:
            multiplier = 1
        return int(float(value) * multiplier)

    def set_thinking_tokens(self, value):
        """
        Set the thinking token budget for models that support it.
        Accepts formats: 8096, "8k", "10.5k", "0.5M", "10K", etc.
        Pass "0" to disable thinking tokens.
        """
        if value is not None:
            num_tokens = self.parse_token_value(value)
            register_default(self.name, thinking=num_tokens)
            self.use_temperature = False
            if not self.extra_params:
                self.extra_params = {}

            extra_body = self.extra_params.setdefault("extra_body", {})

            if self.name.startswith("openrouter/"):
                if num_tokens > 0:
                    extra_body["reasoning"] = {"max_tokens": num_tokens}
                elif "reasoning" in extra_body:
                    del extra_body["reasoning"]
            elif num_tokens > 0:
                extra_body["thinking"] = {
                    "type": "enabled",
                    "budget_tokens": num_tokens,
                }
                # extra_body is authoritative; drop any legacy top-level copy.
                self.extra_params.pop("thinking", None)
            else:
                extra_body.pop("thinking", None)
                self.extra_params.pop("thinking", None)

        # Let the model config pipeline rewrite the generic thinking shape onto
        # the provider-specific litellm param (noop by default).
        format_thinking = nested.getter(self.model_config_defaults, "helpers.format_thinking")
        if callable(format_thinking):
            format_thinking(self.extra_params)

    def get_raw_thinking_tokens(self):
        """Get formatted thinking token budget if available"""
        budget = None
        if self.extra_params:
            if self.name.startswith("openrouter/"):
                reasoning = nested.getter(self.extra_params, "extra_body.reasoning")
                if isinstance(reasoning, dict) and "max_tokens" in reasoning:
                    budget = reasoning["max_tokens"]
            else:
                thinking = nested.getter(self.extra_params, "extra_body.thinking")
                if isinstance(thinking, dict) and "budget_tokens" in thinking:
                    budget = thinking["budget_tokens"]
                elif isinstance(self.extra_params.get("thinking"), dict):
                    # Legacy location (e.g. a flat override_kwargs entry).
                    budget = self.extra_params["thinking"].get("budget_tokens")
        return budget

    def get_thinking_tokens(self):
        budget = self.get_raw_thinking_tokens()
        if budget is not None:
            if budget >= 1024 * 1024:
                value = budget / (1024 * 1024)
                if value == int(value):
                    return f"{int(value)}M"
                else:
                    return f"{value:.1f}M"
            else:
                value = budget / 1024
                if value == int(value):
                    return f"{int(value)}k"
                else:
                    return f"{value:.1f}k"
        return None

    def is_anthropic(self):
        name = self.name.lower()
        if "claude" not in name:
            return
        return True

    def is_ollama(self):
        return self.name.startswith("ollama/") or self.name.startswith("ollama_chat/")

    async def send_completion(
        self,
        messages,
        functions,
        stream,
        temperature=None,
        tools=None,
        max_tokens=None,
        min_wait=0,
        max_wait=2,
        override_kwargs={},
        interrupt_event=None,
        uuid=None,
    ):
        import random

        import xxhash

        if os.environ.get("CECLI_SANITY_CHECK_TURNS"):
            sanity_check_messages(messages)
        messages = model_request_parser(self, messages, tools)
        if self.verbose:
            for message in messages:
                msg_role = message.get("role")
                msg_content = message.get("content") if message.get("content") else ""
                msg_trunc = ""
                if message.get("content"):
                    msg_trunc = message.get("content")[:30]
                print(f"{msg_role} ({len(msg_content)}): {msg_trunc}")
        kwargs = dict(model=self.name, stream=stream)

        kwargs["drop_params"] = True

        if kwargs["stream"]:
            kwargs["stream_options"] = {"include_usage": True}

        if self.use_temperature is not False:
            if temperature is None:
                if isinstance(self.use_temperature, bool):
                    temperature = 0
                else:
                    temperature = float(self.use_temperature)
            kwargs["temperature"] = temperature
        else:
            # Omit temperature entirely when the model does not use it; the
            # key must be dropped even when its override value is falsy (0).
            if override_kwargs and "temperature" in override_kwargs:
                override_kwargs.pop("temperature")

        effective_tools = tools

        if effective_tools is None and functions:
            effective_tools = [dict(type="function", function=f) for f in functions]

        if effective_tools:
            sorted_tools = sorted(
                effective_tools,
                key=lambda x: x.get("function", {}).get("name", "Invalid Name"),
            )

            try:
                # Deep copy to avoid modifying original tool schemas
                sorted_tools = json.loads(json.dumps(sorted_tools))

                for tool in sorted_tools:
                    function_schema = tool.get("function")
                    if function_schema and "description" in function_schema:
                        desc = function_schema.get("description")
                        if isinstance(desc, str):
                            # Escape the description string for JSON, but without the outer quotes.
                            # This is a workaround for issues with special characters in descriptions.
                            function_schema["description"] = json.dumps(desc, ensure_ascii=False)[
                                1:-1
                            ]
            except (TypeError, json.JSONDecodeError):
                # If deep copy fails, proceed with original tools.
                # This is a safeguard.
                pass

            kwargs["tools"] = sorted_tools
            kwargs["tool_choice"] = "auto"

        if functions and len(functions) == 1:
            function = functions[0]
            if "name" in function:
                tool_name = function.get("name")
                if tool_name:
                    kwargs["tool_choice"] = {
                        "type": "function",
                        "function": {"name": tool_name},
                    }

        if self.extra_params:
            kwargs.update(self.extra_params)
        if max_tokens:
            kwargs["max_tokens"] = max_tokens
        if "max_tokens" in kwargs and kwargs["max_tokens"]:
            kwargs["max_completion_tokens"] = kwargs.pop("max_tokens")
        if self.is_ollama():
            # Ollama defaults to ~5m unload unless every request sets keep_alive (see Ollama API docs).
            kwargs.setdefault("keep_alive", -1)
            if "num_ctx" not in kwargs:
                num_ctx = int(self.token_count(messages) * 1.25) + 8192
                kwargs["num_ctx"] = num_ctx
        key = json.dumps(kwargs, sort_keys=True).encode()
        hash_object = xxhash.xxh64(key)
        if "timeout" not in kwargs:
            kwargs["timeout"] = request_timeout
        if self.verbose:
            dump(kwargs)

        if self.debug:
            self._log_messages(messages)

        kwargs["messages"] = messages
        kwargs["prompt_cache_key"] = uuid or GLOBAL_ID

        if not self.is_anthropic() and not self.caches_by_default:
            kwargs["cache_control_injection_points"] = [
                {"location": "message", "role": "system"},
                {"location": "message", "index": -1},
                {"location": "message", "index": -2},
            ]

        if kwargs.get("headers", None):
            kwargs["headers"].update(
                {
                    "User-Agent": f"cecli/{__version__}",
                }
            )
        else:
            kwargs["headers"] = {
                "User-Agent": f"cecli/{__version__}",
            }

        if "GITHUB_COPILOT_TOKEN" in os.environ or self.name.startswith("github_copilot/"):
            kwargs["extra_headers"] = kwargs.get("extra_headers", {}) or {}

            kwargs["extra_headers"].update(
                {
                    "editor-version": "vscode/1.126.0",
                    "editor-plugin-version": "copilot/1.155.0",
                }
            )

        litellm_ex = LiteLLMExceptions()
        retry_delay = 0.125

        retry_config = parse_retry_config(self.retries)
        self.retry_on_unavailable = retry_config["retry_on_unavailable"]
        self.retry_on_forbidden = retry_config["retry_on_forbidden"]
        self.retry_on_unauthorized = retry_config["retry_on_unauthorized"]
        self.retry_backoff_factor = retry_config["retry_backoff_factor"]
        self.retry_timeout = retry_config["retry_timeout"]

        if override_kwargs:
            kwargs = deep_merge(kwargs, override_kwargs)

        kwargs = deep_merge(kwargs, {"allowed_openai_params": ["tools", "tool_choice"]})

        if self._get_fallback_candidates()[0]:
            # Fresh walk each request; benched models are skipped by name, so a
            # primary inside its bench window yields to the first eligible
            # fallback while an expired bench restores the primary.
            self.fallback_state["active"] = 0

            if self._is_benched(self.name):
                self._try_activate_fallback(
                    None, kwargs, stream, bench_for=0, reason="primary benched"
                )

        attempt_count = 0

        if self.debug:
            kwargs["logger_fn"] = self._log_request

        while True:
            try:
                # Add randomized random sleep so improve model provider caching
                # Caches take time to generate, so let them do it
                if self.caches_by_default:
                    if random.random() < 0.25:
                        await asyncio.sleep(random.uniform(min_wait, max_wait))

                attempt_count += 1

                completion_coro = litellm.acompletion(**kwargs)
                res, interrupted = await coroutines.interruptible(completion_coro, interrupt_event)
                if interrupted:
                    raise asyncio.CancelledError("Interrupted during acompletion")

                return hash_object, res
            except litellm.ContextWindowExceededError as err:
                raise err
            except litellm_ex.exceptions_tuple() as err:
                should_retry, ex_info = parse_model_error(retry_config, err)
                exhausted = not should_retry

                custom_retry_delay = self._extract_retry_delay(err)
                if custom_retry_delay is not None:
                    retry_delay = custom_retry_delay
                    should_retry = True
                elif should_retry:
                    retry_delay *= self.retry_backoff_factor

                if retry_delay > self.retry_timeout:
                    exhausted = True
                    should_retry = False

                # Check for non-retryable RateLimitError within ServiceUnavailableError
                if (
                    isinstance(err, litellm.ServiceUnavailableError)
                    and "RateLimitError" in str(err)
                    and 'status_code: 429, message: "Resource has been exhausted' in str(err)
                ):
                    exhausted = True
                    should_retry = False

                if self._should_rotate_key(err, ex_info, kwargs):
                    continue

                is_rate_limit = (
                    ex_info.name
                    in (
                        "RateLimitError",
                        "RouterRateLimitError",
                    )
                    or getattr(err, "status_code", None) == 429
                )

                bench_for = None

                if is_rate_limit and custom_retry_delay is not None:
                    if self._bench_policy_allows_fallback(custom_retry_delay, retry_config):
                        bench_for = custom_retry_delay
                    else:
                        # Short declared reset window: wait it out on this model.
                        exhausted = False

                if exhausted or bench_for is not None:
                    # A model switch never beats the model's first retry; key
                    # rotation (same model) is exempt and runs above regardless.
                    if attempt_count < 2 and self._get_fallback_candidates()[0]:
                        should_retry = True
                        retry_delay = min(retry_delay, 1.0)
                    elif self._try_activate_fallback(
                        err, kwargs, stream, bench_for=bench_for, reason="retries exhausted"
                    ):
                        attempt_count = 0
                        retry_delay = 0.25
                        continue

                if not should_retry:
                    print(f"API Error: {str(err) or repr(err)}")
                    if ex_info.description:
                        print(ex_info.description)
                    if stream:
                        return hash_object, self.model_error_response_stream()
                    else:
                        return hash_object, self.model_error_response()

                print(f"Retrying in {retry_delay:.1f} seconds...")
                print(f"API Error: {str(err) or repr(err)}")
                if interrupt_event:
                    _res, interrupted = await coroutines.interruptible(
                        asyncio.sleep(retry_delay), interrupt_event
                    )
                    if interrupted:
                        raise asyncio.CancelledError("Interrupted during retry sleep")
                else:
                    await asyncio.sleep(retry_delay)
                continue
            except Exception as err:
                if self.debug:
                    import traceback

                    traceback.print_exc()
                raise err

    async def simple_send_with_retries(
        self,
        messages,
        max_tokens=None,
        override_kwargs={},
        coder=None,
    ):
        from cecli.exceptions import LiteLLMExceptions

        litellm_ex = LiteLLMExceptions()
        retry_delay = 0.125
        temperature = None
        tools = None

        retry_config = parse_retry_config(self.retries)
        retry_backoff_factor = retry_config["retry_backoff_factor"]
        retry_timeout = retry_config["retry_timeout"]

        if self.verbose:
            dump(messages)

        if coder:
            temperature = coder.temperature
            tools = coder.get_tool_list()
            merged_kwargs = coder.model_kwargs.copy()
            merged_kwargs.update(override_kwargs)
            override_kwargs = merged_kwargs

        while True:
            try:
                if coder:
                    rate_limit_sleep = getattr(coder, "_rate_limit_sleep", None)
                    if callable(rate_limit_sleep):
                        result = rate_limit_sleep(self)
                        if asyncio.iscoroutine(result):
                            await result

                _hash, response = await self.send_completion(
                    messages=messages,
                    functions=None,
                    stream=False,
                    temperature=temperature,
                    tools=tools,
                    max_tokens=max_tokens,
                    override_kwargs=override_kwargs,
                    uuid=nested.getter(coder, "uuid"),
                )
                if (
                    not response
                    or not hasattr(response, "choices")
                    or not response.choices
                    or nested.getter(response, "choices.0.message.content")
                    == nested.getter(self.model_error_response(), "choices.0.message.content")
                ):
                    return None, None
                res = response.choices[0].message.content
                from cecli.reasoning_tags import remove_reasoning_content

                if coder:
                    coder.record_background_usage_and_cost(messages, response, model=self)

                return remove_reasoning_content(res, self.reasoning_tag), response
            except litellm_ex.exceptions_tuple() as err:
                should_retry, ex_info = parse_model_error(retry_config, err)
                print(str(err))
                if ex_info.description:
                    print(ex_info.description)

                should_retry, retry_delay = self._resolve_retry_attempt(
                    err,
                    should_retry,
                    retry_delay,
                    retry_backoff_factor,
                    retry_timeout,
                )

                if not should_retry:
                    return None, None
                print(f"Retrying in {retry_delay:.1f} seconds...")
                time.sleep(retry_delay)
                continue
            except AttributeError:
                return None, None
            except KeyboardInterrupt:
                # We'll just pass to allow the thread to exit gracefully.
                pass

    async def simple_send_stream_with_retries(
        self,
        messages,
        max_tokens=None,
        override_kwargs=None,
        coder=None,
        on_chunk: Optional[Callable[[str, str, Any], Any]] = None,
    ):
        """Stream completion chunks with retry handling matching simple_send_with_retries.

        Yields ``(delta_text, chunk)`` tuples as chunks arrive from the provider.
        """
        from cecli.exceptions import LiteLLMExceptions

        litellm_ex = LiteLLMExceptions()
        retry_delay = 0.125
        temperature = None
        tools = None
        effective_kwargs = dict(override_kwargs or {})

        retry_config = parse_retry_config(self.retries)
        retry_backoff_factor = retry_config["retry_backoff_factor"]
        retry_timeout = retry_config["retry_timeout"]

        if self.verbose:
            dump(messages)

        if coder:
            temperature = coder.temperature
            tools = coder.get_tool_list()
            merged_kwargs = coder.model_kwargs.copy()
            merged_kwargs.update(effective_kwargs)
            effective_kwargs = merged_kwargs

        while True:
            yielded_any = False

            try:
                if coder:
                    rate_limit_sleep = getattr(coder, "_rate_limit_sleep", None)

                    if callable(rate_limit_sleep):
                        result = rate_limit_sleep(self)

                        if asyncio.iscoroutine(result):
                            await result

                _hash, response_stream = await self.send_completion(
                    messages=messages,
                    functions=None,
                    stream=True,
                    temperature=temperature,
                    tools=tools,
                    max_tokens=max_tokens,
                    override_kwargs=effective_kwargs,
                    uuid=nested.getter(coder, "uuid"),
                )

                if response_stream is None:
                    return

                error_marker = nested.getter(
                    self.model_error_response(), "choices.0.message.content"
                )
                last_usage = [None]

                if hasattr(response_stream, "__aiter__"):
                    async for chunk in response_stream:
                        item = await _process_stream_chunk(
                            chunk, error_marker, on_chunk, last_usage
                        )

                        if item is None:
                            return

                        yielded_any = True
                        yield item
                else:
                    for chunk in response_stream:
                        item = await _process_stream_chunk(
                            chunk, error_marker, on_chunk, last_usage
                        )

                        if item is None:
                            return

                        yielded_any = True
                        yield item

                if coder and last_usage[0] is not None:
                    try:
                        coder.record_background_usage_and_cost(messages, last_usage[0], model=self)
                    except Exception:
                        pass
                return
            except litellm_ex.exceptions_tuple() as err:
                if yielded_any:
                    raise

                should_retry, ex_info = parse_model_error(retry_config, err)
                print(str(err))

                if ex_info.description:
                    print(ex_info.description)

                should_retry, retry_delay = self._resolve_retry_attempt(
                    err,
                    should_retry,
                    retry_delay,
                    retry_backoff_factor,
                    retry_timeout,
                )

                if not should_retry:
                    return

                print(f"Retrying in {retry_delay:.1f} seconds...")
                await asyncio.sleep(retry_delay)
                continue
            except AttributeError:
                if yielded_any:
                    raise

                return
            except KeyboardInterrupt:
                pass
                return

    def model_error_response(self):
        return litellm.ModelResponse(
            choices=[
                litellm.Choices(
                    finish_reason="stop",
                    index=0,
                    message=litellm.Message(
                        content=("Model API Response Error. Please retry the previous request")
                    ),
                )
            ],
            model=self.name,
        )

    async def model_error_response_stream(self):
        yield self.model_error_response()

    def _extract_retry_delay(self, err):
        """
        Extract suggested retry delay (in seconds) from a 429 rate-limit error.

        1. Gemini payload body: Google RPC APIs return `google.rpc.RetryInfo` with
           a `retryDelay` field (e.g. "15.2s") inside the `error.details` array.
        2. HTTP headers fallback: Standard providers (OpenAI, Anthropic, Groq, etc.)
           supply `retry-after` (seconds) or `retry-after-ms` (milliseconds) headers.
        """
        status_code = nested.getter(err, ["status_code", "response.status_code"], None)
        if isinstance(status_code, (int, str, float)) and str(status_code) != "429":
            return None

        # 1. Check Gemini response payload for google.rpc.RetryInfo retryDelay
        candidates = []
        response = nested.getter(err, "response")
        if callable(getattr(response, "json", None)):
            try:
                data = response.json()
                if isinstance(data, dict):
                    candidates.append(data)
            except Exception:
                pass

        sources = [
            response,
            nested.getter(err, "message"),
            nested.getter(err, "body"),
            nested.getter(err, "error"),
            nested.getter(err, "raw_response"),
            str(err) if isinstance(err, Exception) else None,
            err,
        ]

        for src in sources:
            if not src:
                continue
            if isinstance(src, dict):
                candidates.append(src)
            elif isinstance(src, (str, bytes)):
                text_str = src.decode("utf-8", errors="ignore") if isinstance(src, bytes) else src
                for chunk in utils.split_concatenated_json(text_str):
                    try:
                        parsed = json.loads(chunk)
                        if isinstance(parsed, dict):
                            candidates.append(parsed)
                    except Exception:
                        pass
            else:
                text = nested.getter(src, ["text", "content"])
                if isinstance(text, (str, bytes)):
                    text_str = (
                        text.decode("utf-8", errors="ignore") if isinstance(text, bytes) else text
                    )
                    for chunk in utils.split_concatenated_json(text_str):
                        try:
                            parsed = json.loads(chunk)
                            if isinstance(parsed, dict):
                                candidates.append(parsed)
                        except Exception:
                            pass

        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue

            details = nested.getter(candidate, "error.details")
            if isinstance(details, list):
                for item in details:
                    delay_val = nested.getter(item, "retryDelay")
                    if delay_val is not None:
                        delay_str = str(delay_val).strip()
                        if delay_str.endswith("s"):
                            delay_str = delay_str[:-1]
                        try:
                            return float(delay_str)
                        except (ValueError, TypeError):
                            pass

        # 2. Check HTTP headers fallback (retry-after, retry-after-ms)
        headers = nested.getter(err, ["response.headers", "headers"], None)
        if headers is not None:
            retry_after = nested.getter(headers, ["retry-after", "Retry-After"], None)
            if retry_after is not None:
                try:
                    return float(str(retry_after).strip())
                except (ValueError, TypeError):
                    pass

            retry_after_ms = nested.getter(headers, ["retry-after-ms", "Retry-After-Ms"], None)
            if retry_after_ms is not None:
                try:
                    return float(str(retry_after_ms).strip()) / 1000.0
                except (ValueError, TypeError):
                    pass

        return None

    def _resolve_retry_attempt(
        self,
        err,
        should_retry,
        retry_delay,
        retry_backoff_factor,
        retry_timeout,
    ):
        """Apply a provider retry delay or backoff and enforce the retry timeout."""

        custom_retry_delay = self._extract_retry_delay(err)

        if custom_retry_delay is not None:
            retry_delay = custom_retry_delay
            should_retry = True
        elif should_retry:
            retry_delay *= retry_backoff_factor

        if retry_delay > retry_timeout:
            should_retry = False

        return should_retry, retry_delay

    def _log_messages(self, messages, name="message"):
        """
        Log conversation messages to a JSON file.
        """
        os.makedirs(".cecli/logs/messages", exist_ok=True)
        with safe_open(f".cecli/logs/messages/{name}-{time.time()}.log", "w") as f:
            json.dump(
                messages,
                f,
                indent=4,
                ensure_ascii=False,
                default=lambda o: "<not serializable>",
            )

    def _log_request(self, model_call_dict):
        """
        Log model call details to a JSON file.
        """
        os.makedirs(".cecli/logs/litellm", exist_ok=True)
        log_file_path = f".cecli/logs/litellm/request-{time.time()}.log"

        with safe_open(log_file_path, "a") as f:
            json.dump(
                model_call_dict,
                f,
                indent=4,
                ensure_ascii=False,
                default=lambda o: "<not serializable>",
            )
            f.write(",\n")

    def _get_fallback_candidates(self):
        """Return (instantiated chain, active index) for this model, lazily."""
        if self.fallback_state["chain"] is None:
            chain = []

            for name in self._fallback_chain_names():
                try:
                    candidate = Model(name, from_model=self, sub_model=False)
                except Exception as err:
                    if self.io:
                        self.io.tool_warning(f"Invalid fallback model '{name}': {err}")
                    continue
                chain.append(candidate)

            self.fallback_state["chain"] = chain

        return self.fallback_state["chain"], self.fallback_state["active"]

    def _fallback_chain_names(self):
        """Model names to try after this one, resolved from config and aliases."""
        fallbacks = parse_retry_config(self.retries).get("fallbacks") or {}
        models = fallbacks.get("models") or {}
        names = models.get(self.role) or models.get("model") or []

        chain = []

        for name in names:
            if not isinstance(name, str):
                continue
            resolved = MODEL_ALIASES.get(name, name)
            if resolved != self.name and resolved not in chain:
                chain.append(resolved)

        return chain

    def _try_activate_fallback(self, err, kwargs, stream, bench_for=None, reason=None):
        """Switch the request to the next unbenched fallback model.

        Benches the current model, re-derives the model-specific request kwargs
        from the candidate's own configuration and tells the user. Returns True
        when a new model was activated. Cost accounting follows automatically
        because responses echo the swapped model name.
        """
        if self.copy_paste_mode:
            return False

        chain, active = self._get_fallback_candidates()

        if active >= len(chain):
            return False

        now = time.monotonic()
        current = kwargs.get("model") or self.name

        if bench_for is None:
            bench_for = self.retry_timeout

        if bench_for:
            self.fallback_state["benched_until"][current] = now + bench_for

        while active < len(chain) and self._is_benched(chain[active].name, now):
            active += 1

        if active >= len(chain):
            self.fallback_state["active"] = active
            return False

        candidate = chain[active]
        self._apply_fallback_kwargs(kwargs, candidate, stream)
        self.fallback_state["active"] = active + 1
        self.fallback_state["key_tried"] = {}

        detail = reason or "retryable error"
        message = f"Model fallback activated: {current} -> {candidate.name} ({detail})"

        if self.io:
            self.io.tool_warning(message)
        else:
            print(message)

        return True

    def _apply_fallback_kwargs(self, kwargs, candidate, stream):
        """Point an in-flight request's kwargs at a fallback candidate.

        Swaps the model-specific entries (name, provider routing, parameters,
        stream support) while leaving the request-level ones (messages, tools,
        cache key, overrides already merged) untouched. Any primary-specific
        provider params not re-supplied by the candidate are dropped so they
        never leak across a provider switch.
        """
        candidate_kwargs = dict(candidate.extra_params or {})

        for key in (
            "base_url",
            "api_base",
            "custom_llm_provider",
            "extra_headers",
            "api_key",
            "extra_body",
            "num_ctx",
        ):
            if key not in candidate_kwargs:
                kwargs.pop(key, None)

        candidate_kwargs["model"] = candidate.name
        candidate_kwargs["stream"] = stream and candidate.streaming

        if candidate_kwargs["stream"]:
            candidate_kwargs["stream_options"] = {"include_usage": True}
        else:
            candidate_kwargs.pop("stream_options", None)

        if candidate.use_temperature is False:
            kwargs.pop("temperature", None)

        if candidate.is_ollama():
            candidate_kwargs.setdefault("keep_alive", -1)

        kwargs.update({key: value for key, value in candidate_kwargs.items() if value is not None})

        if not candidate.request_timeout:
            kwargs.pop("timeout", None)
        else:
            kwargs["timeout"] = candidate.request_timeout

        effort = self.get_reasoning_effort()

        if effort is not None and "reasoning_effort" in (candidate.accepts_settings or []):
            candidate.set_reasoning_effort(effort)
            kwargs["extra_body"] = candidate.extra_params.get("extra_body", {})

        budget = self.get_raw_thinking_tokens()

        if budget is not None and "thinking_tokens" in (candidate.accepts_settings or []):
            candidate.set_thinking_tokens(budget)
            kwargs["extra_body"] = candidate.extra_params.get("extra_body", {})

    def _is_benched(self, name, now=None):
        until = self.fallback_state["benched_until"].get(name)

        if until is None:
            return False

        if (now or time.monotonic()) < until:
            return True

        self.fallback_state["benched_until"].pop(name, None)

        return False

    def _bench_policy_allows_fallback(self, delay, retry_config):
        """Whether a declared reset window justifies switching instead of waiting."""
        threshold = retry_config.get("min_switch_reset_seconds") or 0

        return threshold <= 0 or delay > threshold

    def _should_rotate_key(self, err, ex_info, kwargs):
        """Rotate to the next configured credential for the provider, if any."""
        is_auth = ex_info.name in ("AuthenticationError", "PermissionDeniedError")
        is_429 = getattr(err, "status_code", None) == 429 or ex_info.name in (
            "RateLimitError",
            "RouterRateLimitError",
        )

        if not (is_auth or is_429):
            return False

        fallbacks = parse_retry_config(self.retries).get("fallbacks") or {}
        provider = self._provider_for_model(kwargs.get("model") or self.name)
        pool = (fallbacks.get("keys") or {}).get(provider) or []

        if provider in ("github_copilot", "bedrock", "bedrock_mantle", "ollama"):
            # Providers with dedicated auth flows ignore a caller-supplied key.
            return False

        if not pool:
            return False

        env_names = [name for name in pool if isinstance(name, str)]
        tried = self.fallback_state["key_tried"].setdefault(provider, set())

        if not tried:
            # The provider default (first set env var) is the key in play now.
            for name in env_names:
                if os.environ.get(name):
                    tried.add(name)
                    break

        for name in env_names:
            if name in tried:
                continue

            value = os.environ.get(name)
            if value:
                kwargs["api_key"] = value
                tried.add(name)

                if self.io:
                    self.io.tool_warning(f"Rotating credential for '{provider}' to {name}")

                return True

        return False

    def _provider_for_model(self, model_name):
        """Return the config provider for an arbitrary model name.

        Mirrors ``_configured_provider`` (configured prefix wins) but works for
        any name, so key pools resolve against the model actually in play even
        after a fallback has swapped kwargs to a different provider.
        """
        prefix = model_name.split("/", 1)[0].lower() if "/" in model_name else ""

        if prefix and model_info_manager.provider_manager.supports_provider(prefix):
            return prefix

        info = model_info_manager.get_model_info(model_name) or {}
        provider = (info.get("litellm_provider") or "").lower()

        if provider:
            return provider

        # Aliases (``gpt-4o``) carry no provider in metadata; the built-in
        # name maps mirror what fast_validate_environment keys on.
        return _MODEL_NAME_DEFAULT_PROVIDER.get(model_name.lower(), prefix)

    def _configured_provider(self) -> str:
        """Return the provider whose config should apply to this model.

        ``info['litellm_provider']`` is unreliable as a config key: litellm's
        model-cost table rewrites it to the upstream vendor for known model
        names (``my-provider/gpt-4o`` -> ``openai``), which hides a user-defined
        provider's settings such as ``supports_stream``. A configured model-name
        prefix wins, mirroring ``helpers.llms.config.resolve_model_config``.
        """
        provider = (self.info.get("litellm_provider") or "").lower()
        prefix = self.name.split("/", 1)[0].lower() if "/" in self.name else ""

        if prefix and model_info_manager.provider_manager.supports_provider(prefix):
            return prefix

        return provider


async def _process_stream_chunk(
    chunk: Any,
    error_marker: Any,
    on_chunk: Optional[Callable[[str, str, Any], Any]],
    last_usage: list[Any],
) -> Optional[tuple[str, Any]]:
    """Process one streamed chunk, returning ``(delta_text, chunk)`` or ``None``."""

    if nested.getter(chunk, "choices.0.message.content") == error_marker:
        return None

    if nested.getter(chunk, "usage") is not None:
        last_usage[0] = chunk

    delta_text = extract_stream_delta_content(chunk)
    reasoning_delta = extract_stream_delta_reasoning(chunk)

    if on_chunk is not None:
        cb_result = on_chunk(delta_text, reasoning_delta, chunk)

        if asyncio.iscoroutine(cb_result):
            await cb_result

    return (delta_text, chunk)


def parse_retry_config(retries_input):
    """
    Parse and normalize retry configuration from a JSON string or dict.
    Returns a unified dict with defaults:
      retry_timeout: 30
      retry_backoff_factor: 1.5
      retry_on_unavailable: True
      retry_on_forbidden: False
      retry_on_empty: False
      retry_on_unauthorized: False
      min_switch_reset_seconds: 0
      fallbacks: {models: {...}, keys: {...}} or None
    """
    config = dict()

    if isinstance(retries_input, str):
        try:
            config = json.loads(retries_input)
        except (json.JSONDecodeError, TypeError, ValueError):
            config = dict()
    elif isinstance(retries_input, dict):
        config = retries_input.copy()

    # Helper to get either hyphenated or underscored key
    def _get(key, default):
        val = config.get(key)
        if val is not None:
            return val
        val = config.get(key.replace("_", "-"))
        if val is not None:
            return val
        return default

    return {
        "retry_timeout": float(_get("retry_timeout", 30)),
        "retry_backoff_factor": float(_get("retry_backoff_factor", 1.5)),
        "retry_on_unavailable": bool(_get("retry_on_unavailable", True)),
        "retry_on_forbidden": bool(_get("retry_on_forbidden", False)),
        "retry_on_unauthorized": bool(_get("retry_on_unauthorized", False)),
        "retry_on_empty": bool(_get("retry_on_empty", False)),
        "min_switch_reset_seconds": float(_get("min_switch_reset_seconds", 0)),
        "fallbacks": _parse_fallbacks(_get("fallbacks", None)),
    }


def _parse_fallbacks(raw):
    """Validate the ``fallbacks`` block of a retries config.

    Accepts shorthand (a bare list, treated as the main chain) or the full
    ``{models: {model|main|agent|weak|editor: [...]}, keys: {provider: [...]}}``
    form. Entries of the wrong shape are dropped, not fatal.
    """
    if not raw:
        return None

    if isinstance(raw, (list, tuple)):
        raw = {"models": {"model": list(raw)}}

    if not isinstance(raw, dict):
        return None

    parsed = {"models": {}, "keys": {}}

    model_sources = raw.get("models", raw.get("model"))

    if isinstance(model_sources, (list, tuple)):
        model_sources = {"model": list(model_sources)}

    if isinstance(model_sources, dict):
        for role, names in model_sources.items():
            if role in ("main",):
                role = "model"
            if isinstance(names, str):
                names = [names]
            if isinstance(names, (list, tuple)):
                parsed["models"][role] = [name for name in names if isinstance(name, str)]

    key_sources = raw.get("keys")

    if isinstance(key_sources, dict):
        for provider, env_names in key_sources.items():
            if isinstance(env_names, str):
                env_names = [env_names]
            if isinstance(env_names, (list, tuple)):
                available = [name for name in env_names if isinstance(name, str)]
                if available:
                    parsed["keys"][str(provider).lower()] = available

    return parsed if parsed["models"] or parsed["keys"] else None


def parse_model_error(retry_config, error):
    """
    Determine whether a model error should be retried and return its metadata.

    ``retry_config`` is the dict produced by :func:`parse_retry_config`; ``error``
    is a litellm exception. Returns a ``(should_retry, ex_info)`` tuple so callers
    can reuse the parsed exception info for messaging.

    Some providers (e.g. vertex_ai_beta) carry the status on ``code`` or omit
    ``status_code`` entirely, so auth failures are matched on the exception name
    first, then on the status/code fields.
    """
    from cecli.exceptions import LiteLLMExceptions

    ex_info = LiteLLMExceptions().get_ex_info(error)

    should_retry = ex_info.retry
    if ex_info.name == "ServiceUnavailableError":
        should_retry = should_retry or retry_config["retry_on_unavailable"]

    if ex_info.name == "PermissionDeniedError":
        should_retry = should_retry or retry_config["retry_on_forbidden"]

    status_code = getattr(error, "status_code", None)
    code = getattr(error, "code", None)
    is_auth_error = (
        ex_info.name in ("AuthenticationError", "PermissionDeniedError")
        or status_code in (401, 403, "401", "403")
        or str(code) in ("401", "403")
    )
    if is_auth_error:
        should_retry = should_retry or retry_config["retry_on_unauthorized"]

    return should_retry, ex_info


def register_models(model_settings_fnames):
    files_loaded = []
    for model_settings_fname in model_settings_fnames:
        if not os.path.exists(model_settings_fname):
            continue
        if not Path(model_settings_fname).read_text().strip():
            continue
        try:
            with safe_open(model_settings_fname, "r") as model_settings_file:
                model_settings_list = yaml.safe_load(model_settings_file)
            for model_settings_dict in model_settings_list:
                model_settings = ModelSettings(**model_settings_dict)
                MODEL_SETTINGS[:] = [ms for ms in MODEL_SETTINGS if ms.name != model_settings.name]
                MODEL_SETTINGS.append(model_settings)
        except Exception as e:
            raise Exception(f"Error loading model settings from {model_settings_fname}: {e}")
        files_loaded.append(model_settings_fname)
    return files_loaded


def register_litellm_models(model_fnames):
    files_loaded = []
    for model_fname in model_fnames:
        if not os.path.exists(model_fname):
            continue
        try:
            data = Path(model_fname).read_text()
            if not data.strip():
                continue
            model_def = json.loads(data)
            if not model_def:
                continue
            model_info_manager.local_model_metadata.update(model_def)
        except Exception as e:
            raise Exception(f"Error loading model definition from {model_fname}: {e}")
        files_loaded.append(model_fname)

    model_info_manager.metadata_files = model_fnames
    return files_loaded


def validate_variables(vars):
    missing = []
    for var in vars:
        if var not in os.environ:
            missing.append(var)
    if missing:
        return dict(keys_in_environment=False, missing_keys=missing)
    return dict(keys_in_environment=True, missing_keys=missing)


async def sanity_check_models(io, main_model):
    problem_main = await sanity_check_model(io, main_model)
    problem_weak = None
    if main_model.weak_model and main_model.weak_model is not main_model:
        problem_weak = await sanity_check_model(io, main_model.weak_model)
    problem_editor = None
    if (
        main_model.editor_model
        and main_model.editor_model is not main_model
        and main_model.editor_model is not main_model.weak_model
    ):
        problem_editor = await sanity_check_model(io, main_model.editor_model)
    return problem_main or problem_weak or problem_editor


async def sanity_check_model(io, model):
    if getattr(model, "copy_paste_transport", "api") == "clipboard":
        return False
    show = False
    if model.missing_keys:
        show = True
        io.tool_warning(f"Warning: {model} expects these environment variables")
        for key in model.missing_keys:
            value = os.environ.get(key, "")
            status = "Set" if value else "Not set"
            io.tool_output(f"- {key}: {status}")
        if platform.system() == "Windows":
            io.tool_output(
                "Note: You may need to restart your terminal or command prompt"
                " for `setx` to take effect."
            )
    elif not model.keys_in_environment:
        if io.verbose:
            show = True
            io.tool_warning(
                f"Warning for {model}: Unknown which environment variables are required."
            )
    await check_for_dependencies(io, model.name)
    if not (model.info.get("max_input_tokens") or model.info.get("max_tokens")):
        show = True
        possible_matches = fuzzy_match_models(model.name)
        # A known model can still lack token limits and costs, so the usual
        # "did you mean" suggestions would just be confusing.
        model_name_lower = model.name.lower()
        is_known_model = any(match.lower() == model_name_lower for match in possible_matches)
        io.tool_warning(
            f"Warning for {model}: The context window size and/or costs are unknown"
            " for this model, using sane defaults."
        )
        if not is_known_model and possible_matches:
            io.tool_output("Did you mean one of these?")
            for match in possible_matches:
                io.tool_output(f"- {match}")
    return show


async def check_for_dependencies(io, model_name):
    """
    Check for model-specific dependencies and install them if needed.

    Args:
        io: The IO object for user interaction
        model_name: The name of the model to check dependencies for
    """
    if model_name.startswith("bedrock/"):
        await check_pip_install_extra(
            io,
            "boto3",
            "AWS Bedrock models require the boto3 package.",
            ["boto3"],
        )
    elif model_name.startswith("vertex_ai/"):
        await check_pip_install_extra(
            io,
            "google.cloud.aiplatform",
            "Google Vertex AI models require the google-cloud-aiplatform package.",
            ["google-cloud-aiplatform"],
        )


def get_chat_model_names(query: str = "") -> list:
    chat_models = set()
    model_metadata = list(litellm.model_cost.items())
    model_metadata += list(model_info_manager.local_model_metadata.items())
    openai_provider_models = model_info_manager.provider_manager.get_models_for_listing()
    model_metadata += list(openai_provider_models.items())
    for orig_model, attrs in model_metadata:
        if attrs.get("mode") != "chat":
            continue
        provider = (attrs.get("litellm_provider") or "").lower()
        if provider:
            prefix = provider + "/"
            if orig_model.lower().startswith(prefix):
                fq_model = orig_model
            else:
                fq_model = f"{provider}/{orig_model}"
            chat_models.add(fq_model)
        chat_models.add(orig_model)

    sorted_models = sorted(chat_models)

    # Fuzzy match against the query when one is provided
    if query:
        try:
            from ngram import NGram
            from rapidfuzz import fuzz, process

            score_cutoff = int(0.3 * 100)
            results = process.extract(
                query,
                sorted_models,
                scorer=fuzz.partial_ratio,
                limit=20,
                score_cutoff=score_cutoff,
            )
            match_names = [match for match, score, _ in results]

            # Re-rank with ngram trigram similarity when result set is small
            if len(match_names) < 100:
                ng = NGram(match_names, N=3)
                reranked = ng.search(query, threshold=0.0)
                match_names = [item for item, score in reranked]

            return match_names
        except ImportError:
            # Fall back to simple substring matching if fuzzy libs unavailable
            query_lower = query.lower()
            return [m for m in sorted_models if query_lower in m.lower()]

    return sorted_models


def fuzzy_match_models(name):
    import difflib
    import fnmatch

    # Handle empty string case - return all models
    if not name:
        return sorted(get_chat_model_names())

    name = name.lower()
    chat_models = get_chat_model_names()

    # Check if the name contains glob patterns
    if "*" in name or "?" in name or "[" in name:
        # Use glob pattern matching
        matching_models = [
            m for m in chat_models if fnmatch.fnmatchcase(m.lower(), "*" + name + "*")
        ]
    else:
        matching_models = [m for m in chat_models if name in m.lower()]

    if matching_models:
        return sorted(set(matching_models))

    # Fall back to fuzzy matching if no glob or substring matches
    models = set(chat_models)
    matching_models = difflib.get_close_matches(name, models, n=3, cutoff=0.8)
    return sorted(set(matching_models))


def print_matching_models(io, search):
    matches = fuzzy_match_models(search)
    if matches:
        io.tool_output(f'Models which match "{search}":')
        for model in matches:
            # Get model info to check for prices
            info = model_info_manager.get_model_info(model)

            # Build price string
            price_parts = []

            # Check for input cost
            input_cost = info.get("input_cost_per_token")
            if input_cost is not None:
                # Convert from per-token to per-1M tokens
                input_cost_per_1m = input_cost * 1000000
                price_parts.append(f"${input_cost_per_1m:.2f}/1m/input")

            # Check for output cost
            output_cost = info.get("output_cost_per_token")
            if output_cost is not None:
                # Convert from per-token to per-1M tokens
                output_cost_per_1m = output_cost * 1000000
                price_parts.append(f"${output_cost_per_1m:.2f}/1m/output")

            # Check for cache cost (if available)
            cache_cost = info.get("cache_cost_per_token")
            if cache_cost is not None:
                # Convert from per-token to per-1M tokens
                cache_cost_per_1m = cache_cost * 1000000
                price_parts.append(f"${cache_cost_per_1m:.2f}/1m/cache")

            # Format the output
            if price_parts:
                price_str = " (" + ", ".join(price_parts) + ")"
                io.tool_output(f"- {model}{price_str}")
            else:
                io.tool_output(f"- {model}")
    else:
        io.tool_output(f'No models match "{search}".')


def get_model_settings_as_yaml():
    from dataclasses import fields

    import yaml

    model_settings_list = []
    defaults = {}
    for field in fields(ModelSettings):
        defaults[field.name] = field.default
    defaults["name"] = "(default values)"
    model_settings_list.append(defaults)
    for ms in sorted(MODEL_SETTINGS, key=lambda x: x.name):
        model_settings_dict = {}
        for field in fields(ModelSettings):
            value = getattr(ms, field.name)
            if value != field.default:
                model_settings_dict[field.name] = value
        model_settings_list.append(model_settings_dict)
        model_settings_list.append(None)
    yaml_str = yaml.dump(
        [ms for ms in model_settings_list if ms is not None],
        default_flow_style=False,
        sort_keys=False,
    )
    return yaml_str.replace("\n- ", "\n\n- ")


def main():
    if len(sys.argv) < 2:
        print("Usage: python models.py <model_name> or python models.py --yaml")
        sys.exit(1)
    if sys.argv[1] == "--yaml":
        yaml_string = get_model_settings_as_yaml()
        print(yaml_string)
    else:
        model_name = sys.argv[1]
        matching_models = fuzzy_match_models(model_name)
        if matching_models:
            print(f"Matching models for '{model_name}':")
            for model in matching_models:
                print(model)
        else:
            print(f"No matching models found for '{model_name}'.")


if __name__ == "__main__":
    main()
