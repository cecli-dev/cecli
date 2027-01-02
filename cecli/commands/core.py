import json
import re
import sys
import weakref
from pathlib import Path

from cecli.commands.utils.registry import CommandRegistry
from cecli.helpers import nested, plugin_manager
from cecli.helpers.file_searcher import handle_core_files
from cecli.helpers.threading import ThreadSafeEvent
from cecli.signals import SwitchCoderSignal


class Commands:
    scraper = None

    # Commands that receive their full argument text for completion (nested
    # hosts and subcommand commands whose names take an argument).
    FULL_ARGS_COMPLETION_COMMANDS = (
        "/queue",
        "/workflows",
        "/mcp",
        "/skills",
        "/use-skill",
        "/sessions",
        "/hooks",
    )

    def _get_coder(self):
        """Return coder via weak reference, or None if collected."""
        if self._coder_ref is not None:
            return self._coder_ref()
        return None

    def _set_coder(self, value):
        """Store coder as weakref to break circular reference chains."""
        self._coder_ref = weakref.ref(value) if value is not None else None

    coder = property(_get_coder, _set_coder)

    def clone(self):
        cloned = Commands(
            self.io,
            None,
            voice_language=self.voice_language,
            voice_input_device=self.voice_input_device,
            voice_format=self.voice_format,
            verify_ssl=self.verify_ssl,
            args=self.args,
            parser=self.parser,
            verbose=self.verbose,
            editor=self.editor,
            original_read_only_fnames=self.original_read_only_fnames,
        )
        cloned.last_command_show_notification = self.last_command_show_notification
        return cloned

    def __init__(
        self,
        io,
        coder,
        voice_language=None,
        voice_input_device=None,
        voice_format=None,
        verify_ssl=True,
        args=None,
        parser=None,
        verbose=False,
        editor=None,
        original_read_only_fnames=None,
    ):
        self.io = io
        # Use weak ref to avoid circular reference chains
        self._coder_ref = weakref.ref(coder) if coder else None
        self.parser = parser
        self.args = args
        self.verbose = verbose
        self.verify_ssl = verify_ssl
        if voice_language == "auto":
            voice_language = None
        self.voice_language = voice_language
        self.voice_format = voice_format
        self.voice_input_device = voice_input_device
        self.help = None
        self.editor = editor
        self.original_read_only_fnames = set(original_read_only_fnames or [])

        customizations = dict()
        try:
            if self.args:
                customizations = nested.getter(self.args, "custom", "{}")
                customizations = json.loads(customizations)
        except (json.JSONDecodeError, TypeError):
            customizations = dict()
            pass

        self.custom_commands = nested.getter(customizations, "command-paths", [])
        self._load_custom_commands(self.custom_commands)

        self.cmd_running_event = ThreadSafeEvent()
        self.cmd_running_event.set()
        self.last_command_show_notification = True

        # Commands that should NOT trigger auto-processing of the queue
        self._MANAGEMENT_COMMANDS = {"queue"}

    def _load_custom_commands(self, custom_commands):
        """
        Load custom commands from plugin paths.

        Args:
            custom_commands: List of file or directory paths to load custom commands from.
                             If None or empty, no custom commands are loaded.
        """
        if not custom_commands:
            return

        for path_str in custom_commands:
            path = Path(path_str)
            try:
                if path.is_dir():
                    # Find all Python files in the directory
                    for py_file in path.glob("*.py"):
                        self._load_command_from_file(py_file)
                else:
                    # If it's a file, try to load it directly
                    if path.exists() and path.suffix == ".py":
                        self._load_command_from_file(path)
            except Exception as e:
                # Log error but continue with other paths
                if self.io:
                    self.io.tool_error(f"Error loading custom commands from {path}: {e}")

    def _load_command_from_file(self, file_path):
        """
        Load a command class from a Python file.

        Args:
            file_path: Path to the Python file to load.
        """
        try:
            # Load the module using plugin_manager
            module = plugin_manager.load_module(str(file_path))

            # Look for a class named exactly "CustomCommand" in the module
            if hasattr(module, "CustomCommand"):
                command_class = getattr(module, "CustomCommand")
                if isinstance(command_class, type):
                    # Register the command class
                    CommandRegistry.register(command_class)
                    if self.io and self.verbose:
                        self.io.tool_output(f"Registered custom command: {command_class.NORM_NAME}")

        except Exception as e:
            # Log error but continue with other files
            if self.io:
                self.io.tool_error(f"Error loading command from {file_path}: {e}")

    def is_command(self, inp):
        return inp[0] in "/!"

    def is_run_command(self, inp):
        return inp and (
            inp[0] in "!" or inp[:5] == "/lint" or inp[:5] == "/test" or inp[:4] == "/run"
        )

    def is_test_command(self, inp):
        return inp and (inp[:5] == "/lint" or inp[:5] == "/test")

    def get_raw_completions(self, cmd):
        assert cmd.startswith("/")
        cmd = cmd[1:]
        cmd = cmd.replace("-", "_")
        raw_completer = getattr(self, f"completions_raw_{cmd}", None)
        return raw_completer

    def get_completions(self, cmd, args="", coder=None):
        assert cmd.startswith("/")
        cmd = cmd[1:]

        alias = CommandRegistry.resolve_alias(cmd)
        if alias:
            cmd, subcommand = alias
            args = f"{subcommand} {args}" if args else f"{subcommand} "

        command_class = CommandRegistry.get_command(cmd)
        if command_class:
            return command_class.get_completions(self.io, coder or self.coder, args)
        return []

    def has_subcommands(self, cmd):
        """Return True when *cmd* declares subcommands."""
        cmd = cmd[1:] if cmd.startswith("/") else cmd
        command_class = CommandRegistry.get_command(cmd)
        return bool(getattr(command_class, "SUBCOMMANDS", ()))

    def uses_full_args_completion(self, cmd):
        """Return True when *cmd* needs its whole argument string for completion."""
        if cmd in self.FULL_ARGS_COMPLETION_COMMANDS:
            return True

        name = cmd[1:] if cmd.startswith("/") else cmd
        return CommandRegistry.resolve_alias(name) is not None

    def at_subcommand_boundary(self, text):
        """Return True when *text* ends after a command or first subcommand token."""
        if not text.endswith(" "):
            return False

        words = text.split()
        if not words or not words[0].startswith("/"):
            return False

        if not self.has_subcommands(words[0]):
            return False

        return len(words) <= 2

    def get_commands(self, include_aliases=True):
        registry_commands = CommandRegistry.list_commands(include_aliases=include_aliases)
        commands = [f"/{cmd}" for cmd in registry_commands]
        return sorted(commands)

    async def execute(self, cmd_name, args, coder=None, **kwargs):
        from cecli.repo import ANY_GIT_ERROR

        active_coder = coder or self.coder
        command_class = CommandRegistry.get_command(cmd_name)

        if not command_class:
            active_coder.io.tool_output(f"Error: Command {cmd_name} not found.")
            return

        alias = CommandRegistry.resolve_alias(cmd_name)
        management_name = alias[0] if alias else cmd_name

        self.last_command_show_notification = command_class.show_completion_notification
        if management_name not in self._MANAGEMENT_COMMANDS:
            self.cmd_running_event.clear()

        try:
            kwargs.update(
                {
                    "original_read_only_fnames": self.original_read_only_fnames,
                    "voice_language": self.voice_language,
                    "voice_format": self.voice_format,
                    "voice_input_device": self.voice_input_device,
                    "verify_ssl": self.verify_ssl,
                    "parser": self.parser,
                    "verbose": self.verbose,
                    "editor": self.editor,
                    "system_args": self.args,
                }
            )
            return await CommandRegistry.execute(
                cmd_name, active_coder.io, active_coder, args, **kwargs
            )
        except ANY_GIT_ERROR as err:
            active_coder.io.tool_error(f"Unable to complete {cmd_name}: {err}")
            return
        except SwitchCoderSignal as e:
            raise e
        except Exception as e:
            active_coder.io.tool_error(f"Error executing command {cmd_name}: {str(e)}")
            return
        finally:
            self.cmd_running_event.set()
            if self.coder.tui and self.coder.tui():
                self.coder.tui().refresh()

    def matching_commands(self, inp, include_aliases=False):
        words = inp.strip().split()
        if not words:
            return
        first_word = words[0]
        rest_inp = inp[len(words[0]) :].strip()
        all_commands = self.get_commands(include_aliases=include_aliases)
        matching_commands = [cmd for cmd in all_commands if cmd.startswith(first_word)]
        return matching_commands, first_word, rest_inp

    async def run(self, inp, coder=None, **kwargs):
        if inp.startswith("/"):
            words = inp.strip().split()
            cmd_name = words[0][1:]
            rest_inp = inp[len(words[0]) :].strip()
            return await self.execute(cmd_name, rest_inp, coder=coder, **kwargs)

        if inp.startswith("!!!"):
            return await self.execute(
                "run", inp[3:], coder=coder, background=True, suppress_add=True
            )
        if inp.startswith("!!"):
            return await self.execute("run", inp[2:], coder=coder, suppress_add=True)
        if inp.startswith("!"):
            return await self.execute("run", inp[1:], coder=coder)
        res = self.matching_commands(inp)
        if res is None:
            return
        matching_commands, first_word, rest_inp = res
        if len(matching_commands) == 1:
            command = matching_commands[0][1:]
            return await self.execute(command, rest_inp, coder=coder, **kwargs)
        elif first_word in matching_commands:
            command = first_word[1:]
            return await self.execute(command, rest_inp, coder=coder, **kwargs)
        elif len(matching_commands) > 1:
            self.io.tool_error(f"Ambiguous command: {', '.join(matching_commands)}")
        else:
            self.io.tool_error(f"Invalid command: {first_word}")

    def get_help_md(self):
        """Show help about all commands in markdown"""
        res = "\n|Command|Description|\n|:------|:----------|\n"
        commands = sorted(self.get_commands(include_aliases=False))
        for cmd in commands:
            cmd_name = cmd[1:]
            command_class = CommandRegistry.get_command(cmd_name)
            if command_class:
                description = command_class.DESCRIPTION
                res += f"| **{cmd}** | {description} |\n"
            else:
                res += f"| **{cmd}** | |\n"
        res += "\n"
        return res

    def _get_session_directory(self):
        """Get the session storage directory, creating it if needed"""
        session_dir = handle_core_files(Path(self.coder.root) / ".cecli" / "sessions")
        session_dir.mkdir(parents=True, exist_ok=True)
        return session_dir

    def _get_session_file_path(self, session_name):
        """Get the full path for a session file"""
        session_dir = self._get_session_directory()
        safe_name = re.sub("[^a-zA-Z0-9_.-]", "_", session_name)
        ext = "" if safe_name[-5:] == ".json" else ".json"
        return session_dir / f"{safe_name}{ext}"


def get_help_md():
    md = Commands(None, None).get_help_md()
    return md


def main():
    md = get_help_md()
    print(md)


if __name__ == "__main__":
    status = main()
    sys.exit(status)
