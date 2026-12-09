import inspect
import json
import logging
import weakref
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from cecli.decoding import safe_open
from cecli.helpers.plugin_manager import load_module

from .base import BaseHook, CommandHook
from .manager import HookManager
from .types import HookType

logger = logging.getLogger(__name__)


class HookRegistry:
    """Registry for loading user-defined hooks from files.

    Per-coder instance managed via WeakKeyDictionary + _uuid_index,
    matching the pattern used by HookManager and ConversationManager.
    """

    _instances = weakref.WeakKeyDictionary()  # coder -> HookRegistry
    _uuid_index = weakref.WeakValueDictionary()  # uuid -> HookRegistry

    def __init__(self, coder):
        """Initialize the hook registry.

        Args:
            coder: The coder instance this registry belongs to.
        """
        self.coder = weakref.ref(coder)
        self.uuid = coder.uuid
        self.hook_manager = HookManager.get_instance(coder)
        self.loaded_modules = set()
        self.diagnostics: List[str] = []

    @classmethod
    def get_instance(cls, coder) -> "HookRegistry":
        """Get or create a HookRegistry for the given coder.

        Uses the same WeakKeyDictionary + _uuid_index pattern as HookManager.

        Args:
            coder: The coder instance.

        Returns:
            The HookRegistry instance for this coder.
        """
        if coder in cls._instances:
            return cls._instances[coder]
        if coder.uuid in cls._uuid_index:
            instance = cls._uuid_index[coder.uuid]
            if instance.get_coder() is not coder:
                instance.coder = weakref.ref(coder)
            cls._instances[coder] = instance
            return instance
        instance = cls(coder)
        cls._instances[coder] = instance
        cls._uuid_index[coder.uuid] = instance
        return instance

    @classmethod
    def destroy_instance(cls, coder_uuid: str):
        """Remove an instance by UUID.

        Args:
            coder_uuid: The UUID of the coder whose registry should be destroyed.
        """
        instance = cls._uuid_index.pop(coder_uuid, None)
        if instance:
            coder = instance.get_coder()
            if coder is not None:
                cls._instances.pop(coder, None)

    def get_coder(self):
        """Return the coder instance, or None if it has been garbage collected."""
        return self.coder()

    def load_hooks_from_directory(self, directory: Path) -> List[str]:
        """Load hooks from a directory containing Python files and JSON hooks."""
        if not directory.exists():
            return []

        loaded_hooks = []

        # Load Python files
        for file_path in directory.glob("*.py"):
            if file_path.name == "__init__.py":
                continue
            hooks = self._load_hooks_from_python_file(file_path)
            loaded_hooks.extend(hooks)

        # Load JSON hooks files (Anthropic format or cecli format)
        for file_path in directory.glob("*.json"):
            hooks = self._load_hooks_from_json_file(file_path)
            loaded_hooks.extend(hooks)

        return loaded_hooks

    def load_hooks_from_config(self, config_file: Path) -> List[str]:
        """Load hooks from a YAML configuration file.

        Accepts both the type-keyed list form (``hooks.<hook_type>: [...]``) and
        the name-keyed mapping form (``hooks.<name>: {...}``).

        Args:
            config_file: Path to YAML configuration file.

        Returns:
            List of hook names that were loaded.
        """
        if not config_file.exists():
            return []

        try:
            with safe_open(config_file, "r") as f:
                config = yaml.safe_load(f)
        except (yaml.YAMLError, IOError) as e:
            self._record_diagnostic(f"Could not load hook config from {config_file}: {e}")
            return []

        if not config:
            return []

        # Anthropic-format content in a .yml file (JSON is valid YAML) is
        # routed to the Anthropic loader instead of the cecli parser.
        if self.detect_format(config) == "anthropic":
            return self.load_anthropic_config(config, source_dir=str(config_file.parent))

        if "hooks" not in config:
            config = {"hooks": config}

        loaded_hooks = []
        hooks_config = config["hooks"]

        if not isinstance(hooks_config, dict):
            self._record_diagnostic(
                f"Hooks configuration must be a mapping, got {type(hooks_config).__name__}"
            )
            return []

        for key, hook_defs in hooks_config.items():
            if isinstance(hook_defs, dict):
                hook = self._create_hook_from_config({"name": key, **hook_defs}, None)

                if hook:
                    self._register_or_count_hook(hook, loaded_hooks)

                continue

            if not isinstance(hook_defs, list):
                self._record_diagnostic(
                    f"Invalid hook entry '{key}' in config: expected a list or mapping, "
                    f"got {type(hook_defs).__name__}"
                )
                continue

            try:
                hook_type = HookType(key)
            except ValueError:
                self._record_diagnostic(f"Invalid hook type '{key}' in config")
                continue

            for hook_def in hook_defs:
                hook = self._create_hook_from_config(hook_def, hook_type)

                if hook:
                    self._register_or_count_hook(hook, loaded_hooks)

        return loaded_hooks

    def _load_hooks_from_json_file(self, file_path: Path) -> List[str]:
        """Load hooks from a JSON file (Anthropic format or cecli format)."""
        try:
            with safe_open(file_path, "r") as f:
                config = json.load(f)
        except (json.JSONDecodeError, IOError) as e:
            print(f"Warning: Could not load hook config from {file_path}: {e}")
            return []

        if not config:
            return []

        if self.detect_format(config) == "anthropic":
            return self.load_anthropic_config(config, source_dir=str(file_path.parent))

        # cecli-format JSON: reuse the YAML config loader (JSON is valid YAML)
        return self.load_hooks_from_config(file_path)

    @staticmethod
    def detect_format(config: Any) -> str:
        """Detect whether a hooks config is Anthropic JSON format or cecli format.

        Anthropic entries are matcher groups ({matcher, hooks: [...]}) while cecli
        entries are flat hook defs ({name, command|file, ...}) that never contain
        a "hooks" key, so the discriminator is unambiguous.
        """
        if not isinstance(config, dict):
            return "cecli"
        hooks_section = config.get("hooks", config)
        if not isinstance(hooks_section, dict):
            return "cecli"
        for event_defs in hooks_section.values():
            if isinstance(event_defs, list):
                for entry in event_defs:
                    if isinstance(entry, dict) and "hooks" in entry:
                        return "anthropic"
        return "cecli"

    def load_anthropic_config(
        self, config: Dict[str, Any], source_dir: Optional[str] = None
    ) -> List[str]:
        """Load an Anthropic JSON hooks configuration.

        Parses the 3-level nesting hooks.<Event> -> matcher groups -> handlers.
        Only "command" handlers are supported in v1; other handler types and
        unknown events are skipped with a warning (never abort the session).

        Args:
            config: Parsed hooks config dict (bare event map or {"hooks": ...}).
            source_dir: Directory the config was loaded from; used to resolve
                ${CLAUDE_PLUGIN_ROOT} in hook commands.

        Returns:
            List of hook names that were loaded.
        """
        from cecli.hooks.anthropic import ANTHROPIC_EVENT_MAP, AnthropicCommandHook

        loaded = []

        hooks_section = config.get("hooks", config)
        if not isinstance(hooks_section, dict):
            print("Warning: Anthropic hooks config must be an object")
            return loaded

        for event_name, matcher_groups in hooks_section.items():
            hook_type = ANTHROPIC_EVENT_MAP.get(event_name)
            if hook_type is None:
                print(f"Warning: Unsupported hook event '{event_name}' skipped")
                continue
            if not isinstance(matcher_groups, list):
                continue

            for group_idx, group in enumerate(matcher_groups):
                if not isinstance(group, dict):
                    continue
                matcher = group.get("matcher", "*")
                handlers = group.get("hooks", [])
                if not isinstance(handlers, list):
                    continue

                for handler_idx, handler in enumerate(handlers):
                    if not isinstance(handler, dict):
                        continue
                    if handler.get("type") != "command":
                        print(
                            f"Warning: Unsupported handler type '{handler.get('type')}'"
                            f" for event '{event_name}' skipped"
                        )
                        continue
                    command = handler.get("command")
                    if not command:
                        print(
                            f"Warning: Command handler for event '{event_name}'"
                            " missing 'command' skipped"
                        )
                        continue

                    # Unique auto-name avoids collisions between multiple
                    # Anthropic hooks (BaseHook would default every instance
                    # to the class name and the second registration fails).
                    name = handler.get("name") or f"anthropic:{event_name}:{group_idx}:{handler_idx}"

                    try:
                        hook = AnthropicCommandHook(
                            command=command,
                            hook_type=hook_type,
                            matcher=matcher,
                            timeout=handler.get("timeout", 600),
                            plugin_root=source_dir,
                            event_name=event_name,
                            name=name,
                            priority=handler.get("priority", 10),
                            enabled=handler.get("enabled", True),
                        )
                    except Exception as e:
                        print(f"Warning: Could not create Anthropic hook '{name}': {e}")
                        continue

                    try:
                        self.hook_manager.register_hook(hook)
                        loaded.append(hook.name)
                    except ValueError as e:
                        # Hook might already be registered; still count as loaded
                        if "already exists" in str(e):
                            loaded.append(hook.name)
                        else:
                            print(f"Warning: Could not register hook '{name}': {e}")

        return loaded

    def _load_hooks_from_python_file(self, file_path: Path) -> List[str]:
        """Load hooks from a Python file."""
        try:
            # Load the module using centralized plugin manager
            module = load_module(file_path)

            # Find all BaseHook subclasses in the module
            hooks = []
            for name, obj in inspect.getmembers(module):
                if (
                    inspect.isclass(obj)
                    and issubclass(obj, BaseHook)
                    and obj != BaseHook
                    and obj != CommandHook
                ):
                    try:
                        # Instantiate the hook
                        hook = obj()
                        self.hook_manager.register_hook(hook)
                        hooks.append(hook.name)
                    except ValueError as e:
                        # Hook might already be registered; still count as loaded
                        if "already exists" in str(e):
                            hooks.append(hook.name)
                        else:
                            print(f"Warning: Could not register hook '{name}': {e}")
                    except Exception as e:
                        print(f"Warning: Could not instantiate hook {name}: {e}")

            # Track loaded module
            self.loaded_modules.add(module.__name__)

            return hooks

        except Exception as e:
            print(f"Warning: Could not load hooks from {file_path}: {e}")
            return []

    def _create_hook_from_config(
        self, hook_def: Dict[str, Any], hook_type: HookType
    ) -> Optional[BaseHook]:
        """Create a hook instance from configuration definition."""
        if not isinstance(hook_def, dict):
            print(f"Warning: Hook definition must be a dictionary, got {type(hook_def)}")
            return None

        # Get hook name
        name = hook_def.get("name")
        if not name:
            print("Warning: Hook definition missing 'name' field")
            return None

        # Get priority, enabled state, and description
        priority = hook_def.get("priority", 10)
        enabled = hook_def.get("enabled", True)
        description = hook_def.get("description")

        # Check if it's a file-based hook or command hook
        if "file" in hook_def:
            # Python file hook
            file_path = Path(hook_def["file"]).expanduser()
            if not file_path.exists():
                print(f"Warning: Hook file not found: {file_path}")
                return None

            # Load the module and find the hook class
            hooks = self._load_hooks_from_python_file(file_path)
            if not hooks:
                print(f"Warning: No hooks found in file: {file_path}")
                return None

            # The hook should have been registered by _load_hooks_from_python_file
            # We need to find it and update its priority/enabled state
            if self.hook_manager.hook_exists(name):
                hook = self.hook_manager._hooks_by_name[name]
                hook.priority = priority
                hook.enabled = enabled
                if description is not None:
                    hook.description = description
                return hook
            else:
                print(f"Warning: Hook '{name}' not found in file {file_path}")
                return None

        elif "command" in hook_def:
            # Command hook
            command = hook_def["command"]
            hook = CommandHook(
                command=command, name=name, priority=priority, enabled=enabled, hook_type=hook_type
            )
            hook.type = hook_type
            if description is not None:
                hook.description = description
            return hook

        else:
            print(f"Warning: Hook '{name}' must have either 'file' or 'command' field")
            return None

    def load_default_hooks(self) -> List[str]:
        """Load hooks from default locations."""
        loaded_hooks = []

        # Load from user's .cecli/hooks directory
        user_hooks_dir = Path.home() / ".cecli" / "hooks"
        if user_hooks_dir.exists():
            hooks = self.load_hooks_from_directory(user_hooks_dir)
            loaded_hooks.extend(hooks)

        # Load from user's .cecli/hooks.yml configuration
        user_config = Path.home() / ".cecli" / "hooks.yml"
        if user_config.exists():
            hooks = self.load_hooks_from_config(user_config)
            loaded_hooks.extend(hooks)

        # Load from project-local .cecli/hooks directory and hooks.yml
        coder = self.get_coder()
        # Mock coders in tests may not carry a root; skip project discovery.
        project_root = getattr(coder, "root", None) if coder is not None else None
        if project_root:
            project_hooks_dir = Path(project_root) / ".cecli" / "hooks"
            if project_hooks_dir.exists():
                hooks = self.load_hooks_from_directory(project_hooks_dir)
                loaded_hooks.extend(hooks)

            project_config = Path(project_root) / ".cecli" / "hooks.yml"
            if project_config.exists():
                hooks = self.load_hooks_from_config(project_config)
                loaded_hooks.extend(hooks)

        return loaded_hooks

    def load_hooks_from_json(self, json_string: str) -> List[str]:
        """Load hooks from a JSON string (Anthropic or cecli format).

        Args:
            json_string: JSON string containing hooks configuration.

        Returns:
            List of hook names that were loaded.
        """
        import tempfile

        try:
            config_data = json.loads(json_string)
        except json.JSONDecodeError as e:
            print(f"Error: Invalid JSON string for hooks configuration: {e}")
            return []
        except Exception as e:
            print(f"Error loading hooks from JSON: {e}")
            return []

        if not config_data:
            return []

        # Anthropic format loads directly; no YAML round-trip needed.
        if self.detect_format(config_data) == "anthropic":
            return self.load_anthropic_config(config_data)

        # cecli format: convert to YAML and reuse the config loader
        try:
            yaml_data = yaml.dump(config_data)

            with tempfile.NamedTemporaryFile(mode="w", suffix=".yml", delete=False) as temp_file:
                temp_file.write(yaml_data)
                temp_file_path = Path(temp_file.name)

            try:
                loaded_hooks = self.load_hooks_from_config(temp_file_path)
            finally:
                temp_file_path.unlink(missing_ok=True)

            return loaded_hooks

        except json_module.JSONDecodeError as e:
            self._record_diagnostic(f"Invalid JSON string for hooks configuration: {e}")
            return []
        except Exception as e:
            self._record_diagnostic(f"Error loading hooks from JSON: {e}")
            return []

    def reload_hooks(self) -> List[str]:
        """Reload all hooks from default locations."""
        self.hook_manager.clear()
        self.loaded_modules.clear()
        self.diagnostics.clear()

        try:
            from cecli.helpers.plugin_manager import module_cache

            module_cache.clear()
        except ImportError:
            pass

        return self.load_default_hooks()

    def _record_diagnostic(self, message: str) -> None:
        """Record a loader warning/error for callers and emit it to the logger."""
        self.diagnostics.append(message)
        logger.warning(message)

    def _register_or_count_hook(self, hook: BaseHook, loaded_hooks: List[str]) -> None:
        """Register a hook or count it when already registered."""
        try:
            self.hook_manager.register_hook(hook)
            loaded_hooks.append(hook.name)
        except ValueError as e:
            if "already exists" in str(e):
                loaded_hooks.append(hook.name)
            else:
                self._record_diagnostic(f"Could not register hook '{hook.name}': {e}")

    def _instantiate_hooks_from_python_file(self, file_path: Path) -> List[BaseHook]:
        """Load a Python file and instantiate all BaseHook subclasses found inside."""
        try:
            module = load_module(file_path)
            hooks: List[BaseHook] = []

            for name, obj in inspect.getmembers(module):
                if (
                    inspect.isclass(obj)
                    and issubclass(obj, BaseHook)
                    and obj != BaseHook
                    and obj != CommandHook
                ):
                    try:
                        hooks.append(obj())
                    except Exception as e:
                        self._record_diagnostic(f"Could not instantiate hook {name}: {e}")

            self.loaded_modules.add(module.__name__)
            return hooks
        except Exception as e:
            self._record_diagnostic(f"Could not load hooks from {file_path}: {e}")
            return []

    def _load_hooks_from_python_file(self, file_path: Path) -> List[str]:
        """Load and register hooks from a Python file."""
        loaded: List[str] = []

        for hook in self._instantiate_hooks_from_python_file(file_path):
            self._register_or_count_hook(hook, loaded)

        return loaded

    def _create_hook_from_config(
        self, hook_def: Dict[str, Any], hook_type: Optional[HookType]
    ) -> Optional[BaseHook]:
        """Create a hook instance from a configuration definition.

        Accepts ``path`` as an alias for ``file`` and allows ``hook_type=None``
        so name-keyed definitions can infer the hook type from the Python class
        (or an explicit ``type`` field for command hooks).
        """
        if not isinstance(hook_def, dict):
            self._record_diagnostic(
                f"Hook definition must be a dictionary, got {type(hook_def).__name__}"
            )
            return None

        name = hook_def.get("name")

        if not name:
            self._record_diagnostic("Hook definition missing 'name' field")
            return None

        declared_type = None
        raw_type = hook_def.get("type")

        if raw_type is not None:
            try:
                declared_type = (
                    raw_type if isinstance(raw_type, HookType) else HookType(str(raw_type))
                )
            except ValueError:
                self._record_diagnostic(f"Invalid hook type '{raw_type}' for hook '{name}'")
                return None

            if hook_type is not None and declared_type != hook_type:
                self._record_diagnostic(
                    f"Hook '{name}' declares type '{declared_type.value}' which conflicts "
                    f"with container type '{hook_type.value}'"
                )
                return None

        effective_type = hook_type or declared_type
        priority = hook_def.get("priority", 10)
        enabled = hook_def.get("enabled", True)
        description = hook_def.get("description")

        raw_file = hook_def.get("file") or hook_def.get("path")

        if raw_file:
            file_path = Path(raw_file).expanduser()

            if not file_path.exists():
                self._record_diagnostic(f"Hook file not found: {file_path}")
                return None

            candidates = self._instantiate_hooks_from_python_file(file_path)

            if not candidates:
                self._record_diagnostic(f"No hooks found in file: {file_path}")
                return None

            hook = next((h for h in candidates if h.name == name), None)

            if hook is None and len(candidates) == 1:
                hook = candidates[0]

            if hook is None:
                self._record_diagnostic(f"Hook '{name}' not found in file {file_path}")
                return None

            if effective_type is not None and hook.type != effective_type:
                self._record_diagnostic(
                    f"Hook '{hook.name}' has class type '{hook.type.value}' which conflicts "
                    f"with expected type '{effective_type.value}'"
                )
                return None

            already_registered = self.hook_manager.hook_exists(hook.name)

            if already_registered:
                hook = self.hook_manager._hooks_by_name[hook.name]

            hook.priority = priority
            hook.enabled = enabled

            if description is not None:
                hook.description = description

            if already_registered:
                self.hook_manager.resort_hooks(hook.type.value)

            return hook

        if "command" in hook_def:
            if effective_type is None:
                self._record_diagnostic(
                    f"Command hook '{name}' must specify a 'type' when configured by name"
                )
                return None

            command = hook_def["command"]
            hook = CommandHook(
                command=command,
                name=name,
                priority=priority,
                enabled=enabled,
                hook_type=effective_type,
            )
            hook.type = effective_type

            if description is not None:
                hook.description = description

            return hook

        self._record_diagnostic(f"Hook '{name}' must have a 'file', 'path', or 'command' field")
        return None
