import ast
import asyncio
import base64
import functools
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from io import StringIO
from pathlib import Path

from prompt_toolkit.completion import Completer, Completion, ThreadedCompleter
from prompt_toolkit.cursor_shapes import ModalCursorShapeConfig
from prompt_toolkit.enums import EditingMode
from prompt_toolkit.filters import Condition, is_searching
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.vi_state import InputMode
from prompt_toolkit.keys import Keys
from prompt_toolkit.output.vt100 import is_dumb_terminal
from prompt_toolkit.shortcuts import CompleteStyle, PromptSession
from prompt_toolkit.styles import Style
from rich.color import ColorParseError
from rich.columns import Columns
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape
from rich.spinner import SPINNERS
from rich.style import Style as RichStyle
from rich.text import Text

from cecli.decoding import safe_open
from cecli.helpers import coroutines
from cecli.helpers.threading import ThreadSafeEvent
from cecli.report import update_error_prefix
from cecli.signals import ReloadProgramSignal, SwitchCoderSignal

from .dump import dump  # noqa: F401
from .editor import pipe_editor
from .interruptible_input import InterruptibleInput
from .utils import is_media_file, run_fzf
from .waiting import Spinner

# Constants
NOTIFICATION_MESSAGE = "cecli is waiting for your input"


def ensure_hash_prefix(color):
    """Ensure hex color values have a # prefix."""
    if not color:
        return color
    if isinstance(color, str) and color.strip() and not color.startswith("#"):
        # Check if it's a valid hex color (3 or 6 hex digits)
        if all(c in "0123456789ABCDEFabcdef" for c in color) and len(color) in (3, 6):
            return f"#{color}"
    return color


def restore_multiline(func):
    """Decorator to restore multiline mode after function execution"""

    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        orig_multiline = self.multiline_mode
        self.multiline_mode = False
        try:
            return func(self, *args, **kwargs)
        except Exception:
            raise
        finally:
            self.multiline_mode = orig_multiline

    return wrapper


def restore_multiline_async(func):
    """Decorator to restore multiline mode after async function execution"""

    @functools.wraps(func)
    async def wrapper(self, *args, **kwargs):
        orig_multiline = self.multiline_mode
        self.multiline_mode = False
        try:
            return await func(self, *args, **kwargs)
        except Exception:
            raise
        finally:
            self.multiline_mode = orig_multiline

    return wrapper


def without_input_history(func):
    """Decorator to temporarily disable history saving for the prompt session buffer."""

    @functools.wraps(func)
    async def wrapper(self, *args, **kwargs):
        orig_buf_append = None
        try:
            orig_buf_append = self.prompt_session.default_buffer.append_to_history
            self.prompt_session.default_buffer.append_to_history = (
                lambda: None
            )  # Replace with no-op
        except AttributeError:
            pass

        try:
            return await func(self, *args, **kwargs)
        except Exception:
            raise
        finally:
            if orig_buf_append:
                self.prompt_session.default_buffer.append_to_history = orig_buf_append

    return wrapper


class CommandCompletionException(Exception):
    """Raised when a command should use the normal autocompleter instead of
    command-specific completion."""

    pass


@dataclass
class ConfirmGroup:
    preference: str = None
    show_group: bool = True

    def __init__(self, items=None):
        if items is not None:
            self.show_group = len(items) > 1


class AutoCompleter(Completer):
    def __init__(
        self, root, rel_fnames, addable_rel_fnames, commands, encoding, abs_read_only_fnames=None
    ):
        self.addable_rel_fnames = addable_rel_fnames
        self.rel_fnames = rel_fnames
        self.encoding = encoding
        self.abs_read_only_fnames = abs_read_only_fnames or []

        fname_to_rel_fnames = defaultdict(list)
        for rel_fname in addable_rel_fnames:
            fname = os.path.basename(rel_fname)
            if fname != rel_fname:
                fname_to_rel_fnames[fname].append(rel_fname)
        self.fname_to_rel_fnames = fname_to_rel_fnames

        self.words = set()

        self.commands = commands
        self.command_completions = dict()
        if commands:
            self.command_names = self.commands.get_commands()
        else:
            self.command_names = []

        for rel_fname in addable_rel_fnames:
            self.words.add(rel_fname)

        for rel_fname in rel_fnames:
            self.words.add(rel_fname)

        all_fnames = [Path(root) / rel_fname for rel_fname in rel_fnames]
        if abs_read_only_fnames:
            all_fnames.extend(abs_read_only_fnames)

        self.all_fnames = all_fnames
        self.tokenized = False

    def tokenize(self):
        if self.tokenized:
            return
        self.tokenized = True

        # Performance optimization for large file sets
        if len(self.all_fnames) > 100:
            # Skip tokenization for very large numbers of files to avoid input lag
            self.tokenized = True
            return

        # Limit number of files to process to avoid excessive tokenization time
        process_fnames = self.all_fnames
        if len(process_fnames) > 50:
            # Only process a subset of files to maintain responsiveness
            process_fnames = process_fnames[:50]

        from pygments.lexers import guess_lexer_for_filename
        from pygments.token import Token

        for fname in process_fnames:
            try:
                with safe_open(fname, "r") as f:
                    content = f.read()
            except (FileNotFoundError, UnicodeDecodeError, IsADirectoryError):
                continue
            try:
                lexer = guess_lexer_for_filename(fname, content)
            except Exception:  # On Windows, bad ref to time.clock which is deprecated
                continue

            tokens = list(lexer.get_tokens(content))
            self.words.update(
                (token[1], f"`{token[1]}`") for token in tokens if token[0] in Token.Name
            )

    def get_command_completions(self, document, complete_event, text, words):
        if len(words) == 1 and not text[-1].isspace():
            # Handle command completion (e.g., typing "/ad" should complete to "/add")
            partial = words[0].lower()
            # Strip leading '/' if present for comparison with command names
            if partial.startswith("/"):
                partial = partial[1:]
            # Compare with command names without leading '/'
            candidates = [cmd for cmd in self.command_names if cmd[1:].startswith(partial)]
            for candidate in sorted(candidates):
                # Advance to the subcommand section, but never emit two
                # spaces in a row when the user already typed one.
                suffix = " " if self.commands.has_subcommands(candidate) else ""
                yield Completion(candidate.rstrip() + suffix, start_position=-len(words[-1]))
            return

        # Handle command followed by space: trigger auto-completion with empty partial
        if text[-1].isspace():
            # We have a command followed by space, trigger auto-completion with empty string
            if len(words) == 1:
                # Command with no arguments yet, just a trailing space
                partial = ""
                # We need to get the command name without the trailing space
                # The command is words[0] but might have leading '/'
                cmd_text = words[0]
            else:
                # Command with arguments and trailing space
                partial = ""
                cmd_text = text.rstrip()  # Remove trailing space for matching
        else:
            # No trailing space
            if len(words) <= 1:
                return
            partial = words[-1].lower()
            cmd_text = text

        # Pass the text (without trailing space if present) to matching_commands
        matches, matched_cmd, _ = self.commands.matching_commands(
            cmd_text.rstrip(), include_aliases=True
        )
        if not matches:
            return

        if len(matches) == 1:
            cmd = matches[0]
        elif matched_cmd in matches:
            cmd = matched_cmd
        else:
            return

        raw_completer = self.commands.get_raw_completions(cmd)
        if raw_completer:
            yield from raw_completer(document, complete_event)
            return

        if self.commands.uses_full_args_completion(cmd):
            nested_text = text[len(words[0]) :].lstrip()
            candidates = self.commands.get_completions(cmd, nested_text)
            # The substring filter and start_position below operate on the last
            # word; an empty/trailing-space nested text means "no partial yet".
            if not nested_text or nested_text[-1].isspace():
                partial = ""
            else:
                partial = nested_text.split()[-1].lower()
        else:
            candidates = self.commands.get_completions(cmd, partial)

        if candidates is None:
            return

        candidates = [word for word in candidates if partial in word.lower()]

        for candidate in sorted(candidates):
            # Calculate start position based on partial, not words[-1]
            # When partial is empty (trailing space), start_position should be 0
            # When partial is not empty, replace that many characters
            start_position = -len(partial) if partial else 0
            yield Completion(candidate, start_position=start_position)

    def get_completions(self, document, complete_event):
        self.tokenize()

        text = document.text_before_cursor
        words = text.split()
        if not words:
            return

        if text and text[-1].isspace() and not text.startswith("/"):
            # don't keep completing after a space for non-commands
            # For commands, we want to allow completion with empty string partial
            return

        if text[0] == "/":
            try:
                yield from self.get_command_completions(document, complete_event, text, words)
                return
            except CommandCompletionException:
                # Fall through to normal completion
                pass

        candidates = self.words
        candidates.update(set(self.fname_to_rel_fnames))
        candidates = [word if type(word) is tuple else (word, word) for word in candidates]

        last_word = words[-1]

        # Only provide completions if the user has typed at least 3 characters
        if len(last_word) < 3:
            return

        completions = []
        for word_match, word_insert in candidates:
            if word_match.lower().startswith(last_word.lower()):
                completions.append((word_insert, -len(last_word), word_match))

                rel_fnames = self.fname_to_rel_fnames.get(word_match, [])
                if rel_fnames:
                    for rel_fname in rel_fnames:
                        completions.append((rel_fname, -len(last_word), rel_fname))

        for ins, pos, match in sorted(completions):
            yield Completion(ins, start_position=pos, display=match)


class InputOutput:
    num_error_outputs = 0
    num_user_asks = 0
    clipboard_watcher = None
    bell_on_next_input = False
    notifications_command = None
    encoding = "utf-8"
    VALID_STYLES = {"bold", "red", "green", "blue", "bright_cyan"}
    VALID_OPEN_TAG_PATTERN = re.compile(
        r"\\\[(" + "|".join(re.escape(s) for s in VALID_STYLES) + r")\]"
    )
    VALID_CLOSE_TAG_PATTERN = re.compile(
        r"\\\[/(?:" + "|".join(re.escape(s) for s in VALID_STYLES) + r"|)]"
    )

    def __init__(
        self,
        pretty=True,
        timestamps=False,
        timestamp_format="%Y-%m-%dT%H:%M:%S",
        yes=None,
        input_history_file=None,
        chat_history_file=None,
        input=None,
        output=None,
        user_input_color="blue",
        tool_output_color=None,
        tool_error_color="red",
        tool_warning_color="#ffd700",
        assistant_output_color=None,
        completion_menu_color=None,
        completion_menu_bg_color=None,
        completion_menu_current_color=None,
        completion_menu_current_bg_color=None,
        code_theme="default",
        encoding="utf-8",
        line_endings="platform",
        dry_run=False,
        editingmode="EMACS",
        fancy_input=True,
        file_watcher=None,
        multiline_mode=False,
        root=".",
        notifications=False,
        notifications_command=None,
        notification_bell=False,
        verbose=False,
        show_spinner=True,
        render_markdown=False,
    ):
        self.console = Console()
        self.pretty = pretty
        self.timestamps = timestamps
        self.timestamp_format = timestamp_format
        self.render_markdown_enabled = render_markdown
        if chat_history_file is not None:
            self.chat_history_file = Path(chat_history_file)
        else:
            self.chat_history_file = None

        self.placeholder = None
        self.prompt_session = None
        self.interrupted = False
        self.never_prompts = set()
        self.editingmode = editingmode
        self.multiline_mode = multiline_mode
        self.bell_on_next_input = False
        self.notifications = notifications
        self.notification_bell = notification_bell
        self.custom_notification_command = False
        self.verbose = verbose
        self.profile_start_time = None
        self.profile_last_time = None
        self.last_notification_time = 0

        # Variables used to interface with base_coder
        self.coder = None
        self.input_task = None
        self.output_task = None
        self.linear = False

        # State tracking for confirmation input
        self.confirmation_in_progress_event = ThreadSafeEvent()
        self.confirmation_in_progress_event.set()  # Initially set, meaning no confirmation in progress
        self.confirmation_acknowledgement = False
        self.confirmation_input_active = False
        self.saved_input_text = ""

        if notifications_command is not None:
            # Custom notification command overrides everything
            self.notifications_command = notifications_command
            self.custom_notification_command = True
        elif notification_bell and not notifications:
            # Bell only mode - no command needed, _send_notification will fallback to bell
            self.notifications_command = None
        elif notifications:
            # Generate default notification command based on notification_bell flag
            include_bell = notification_bell is not False
            self.notifications_command = self.get_default_notification_command(bell=include_bell)
        else:
            self.notifications_command = None

        no_color = os.environ.get("NO_COLOR")
        if no_color is not None and no_color != "":
            pretty = False

        self.user_input_color = ensure_hash_prefix(user_input_color) if pretty else None
        self.tool_output_color = ensure_hash_prefix(tool_output_color) if pretty else None
        self.tool_error_color = ensure_hash_prefix(tool_error_color) if pretty else None
        self.tool_warning_color = ensure_hash_prefix(tool_warning_color) if pretty else None
        self.assistant_output_color = ensure_hash_prefix(assistant_output_color)
        self.completion_menu_color = ensure_hash_prefix(completion_menu_color) if pretty else None
        self.completion_menu_bg_color = (
            ensure_hash_prefix(completion_menu_bg_color) if pretty else None
        )
        self.completion_menu_current_color = (
            ensure_hash_prefix(completion_menu_current_color) if pretty else None
        )
        self.completion_menu_current_bg_color = (
            ensure_hash_prefix(completion_menu_current_bg_color) if pretty else None
        )

        self.fzf_available = shutil.which("fzf")
        if not self.fzf_available and self.verbose:
            print(
                "Warning: fzf not found, fuzzy finder features will be disabled. Install it for"
                " enhanced file/history search."
            )

        self.code_theme = code_theme

        self._stream_buffer = ""
        self._stream_line_count = 0

        self.input = input
        self.output = output

        self.pretty = pretty
        self.timestamps = timestamps
        self.timestamp_format = timestamp_format
        if self.output:
            self.pretty = False

        self.yes = yes
        self.approvals = None
        self.group_responses = dict()

        self.input_history_file = input_history_file
        if self.input_history_file:
            try:
                Path(self.input_history_file).parent.mkdir(parents=True, exist_ok=True)
            except (PermissionError, OSError) as e:
                print(f"Warning: Could not create directory for input history: {e}")
                self.input_history_file = None

        if chat_history_file is not None:
            self.chat_history_file = Path(chat_history_file)
        else:
            self.chat_history_file = None

        self.encoding = encoding
        valid_line_endings = {"platform", "lf", "crlf", "preserve"}
        if line_endings not in valid_line_endings:
            raise ValueError(
                f"Invalid line_endings value: {line_endings}. "
                f"Must be one of: {', '.join(valid_line_endings)}"
            )
        self.line_endings = line_endings
        self.newline = (
            None
            if line_endings in ("platform", "preserve")
            else "\n" if line_endings == "lf" else "\r\n"
        )
        self.dry_run = dry_run
        current_time = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        self.is_dumb_terminal = is_dumb_terminal()
        self.is_tty = sys.stdout.isatty()
        if self.is_dumb_terminal:
            self.pretty = False
            fancy_input = False

        # Spinner state
        self.spinner_active = show_spinner
        self.spinner_running = False
        self.spinner_text = ""
        self.last_spinner_text = ""
        self.spinner_suffix = ""
        self.spinner_frame_index = 0
        self.spinner_last_frame_index = 0
        self.unicode_palette = "░█"
        self.fallback_spinner = None
        self.fallback_spinner_enabled = show_spinner
        self.interruptible_input = None
        if fancy_input:
            # If unicode is supported, use the rich 'dots2' spinner, otherwise an ascii fallback
            if self._spinner_supports_unicode():
                self.spinner_frames = SPINNERS["dots2"]["frames"]
            else:
                # A simple ascii spinner
                self.spinner_frames = SPINNERS["line"]["frames"]
            from prompt_toolkit.lexers import PygmentsLexer
            from pygments.lexers import MarkdownLexer
            # Initialize PromptSession only if we have a capable terminal
            session_kwargs = {
                "input": self.input,
                "output": self.output,
                "lexer": PygmentsLexer(MarkdownLexer),
                "editing_mode": EditingMode(self.editingmode),
                "bottom_toolbar": self.get_bottom_toolbar,
            }
            if self.editingmode == "VI":
                session_kwargs["cursor"] = ModalCursorShapeConfig()
            if self.input_history_file is not None:
                session_kwargs["history"] = FileHistory(self.input_history_file)
            try:
                self.prompt_session = PromptSession(**session_kwargs)
                self.console = Console()  # pretty console
            except Exception as err:
                self.console = Console(force_terminal=False, no_color=True)
                print(f"Error: Can't initialize prompt toolkit: {err}")  # non-pretty
        else:
            self.console = Console(force_terminal=False, no_color=True)  # non-pretty
            if self.is_dumb_terminal:
                print("Detected dumb terminal, disabling fancy input and pretty output.")

        self.file_watcher = file_watcher
        self.root = root
        # Validate color settings after console is initialized
        self._validate_color_settings()
        self.append_chat_history(f"\n# cecli chat started at {current_time}\n\n")

    def get_confirmation_acknowledgement(self) -> bool:
        """Return whether a confirmation acknowledgement is pending."""
        return bool(self.confirmation_acknowledgement)

    def set_confirmation_acknowledgement(self, acknowledged: bool = True) -> None:
        """Mark the confirmation acknowledgement as set or cleared."""
        self.confirmation_acknowledgement = acknowledged

    def _spinner_supports_unicode(self) -> bool:
        """Check if the terminal supports Unicode spinner characters."""
        if not self.is_tty:
            return False
        try:
            out = self.unicode_palette
            out += "\b" * len(self.unicode_palette)
            out += " " * len(self.unicode_palette)
            out += "\b" * len(self.unicode_palette)
            sys.stdout.write(out)
            sys.stdout.flush()
            return True
        except UnicodeEncodeError:
            return False
        except Exception:
            return False

    def start_spinner(self, text, update_last_text=True, **kwargs):
        """Start the spinner."""
        self.stop_spinner()

        if not self.spinner_active or self.linear:
            return

        if self.prompt_session:
            if not self.fallback_spinner_enabled:
                return
            self.spinner_running = True
            self.spinner_text = text
            self.spinner_frame_index = self.spinner_last_frame_index
            self.spinner_suffix = ""

            if update_last_text:
                self.last_spinner_text = text
        elif self.fallback_spinner_enabled:
            self.fallback_spinner = Spinner(text)
            self.fallback_spinner.step()
            self.last_spinner_text = text

    def update_spinner(self, text):
        if not self.spinner_active:
            return

        self.spinner_text = text

    def update_spinner_suffix(self, text=None):
        if not self.spinner_active:
            return

        if text:
            self.spinner_suffix = f" • {text[:16].strip()}"
        else:
            self.spinner_suffix = ""

    def stop_spinner(self):
        """Stop the spinner."""
        self.spinner_running = False
        self.spinner_text = ""
        self.spinner_suffix = ""

        # Keep last frame index to avoid spinner "jumping" on restart
        self.spinner_last_frame_index = self.spinner_frame_index
        if self.fallback_spinner and self.fallback_spinner_enabled:
            self.fallback_spinner.end()
            self.fallback_spinner = None

    def get_bottom_toolbar(self):
        """Get the current spinner frame and text for the bottom toolbar."""
        if not self.spinner_running or not self.spinner_frames or self.linear:
            return None

        frame = self.spinner_frames[self.spinner_frame_index]
        self.spinner_frame_index = (self.spinner_frame_index + 1) % len(self.spinner_frames)

        return f"{frame} {self.spinner_text}{self.spinner_suffix}"

    def _validate_color_settings(self):
        """Validate configured color strings and reset invalid ones."""
        color_attributes = [
            "user_input_color",
            "tool_output_color",
            "tool_error_color",
            "tool_warning_color",
            "assistant_output_color",
            "completion_menu_color",
            "completion_menu_bg_color",
            "completion_menu_current_color",
            "completion_menu_current_bg_color",
        ]
        for attr_name in color_attributes:
            color_value = getattr(self, attr_name, None)
            if color_value:
                try:
                    # Try creating a style to validate the color
                    RichStyle(color=color_value)
                except ColorParseError as e:
                    self.console.print(
                        "[bold red]Warning:[/bold red] Invalid configuration for"
                        f" {attr_name}: '{color_value}'. {e}. Disabling this color."
                    )
                    setattr(self, attr_name, None)  # Reset invalid color to None

    def _get_style(self):
        style_dict = {}
        if not self.pretty:
            return Style.from_dict(style_dict)

        if self.user_input_color:
            style_dict.setdefault("", self.user_input_color)
            style_dict.update(
                {
                    "pygments.literal.string": f"bold italic {self.user_input_color}",
                }
            )
            style_dict["bottom-toolbar"] = f"{self.user_input_color} noreverse"

        # Conditionally add 'completion-menu' style
        completion_menu_style = []
        if self.completion_menu_bg_color:
            completion_menu_style.append(f"bg:{self.completion_menu_bg_color}")
        if self.completion_menu_color:
            completion_menu_style.append(self.completion_menu_color)
        if completion_menu_style:
            style_dict["completion-menu"] = " ".join(completion_menu_style)

        # Conditionally add 'completion-menu.completion.current' style
        completion_menu_current_style = []
        if self.completion_menu_current_bg_color:
            completion_menu_current_style.append(self.completion_menu_current_bg_color)
        if self.completion_menu_current_color:
            completion_menu_current_style.append(f"bg:{self.completion_menu_current_color}")
        if completion_menu_current_style:
            style_dict["completion-menu.completion.current"] = " ".join(
                completion_menu_current_style
            )

        return Style.from_dict(style_dict)

    def read_image(self, filename):
        try:
            with safe_open(str(filename), "rb") as image_file:
                encoded_string = base64.b64encode(image_file.read())
                return encoded_string.decode("utf-8")
        except OSError as err:
            self.tool_error(f"{filename}: unable to read: {err}")
            return
        except FileNotFoundError:
            self.tool_error(f"{filename}: file not found error")
            return
        except IsADirectoryError:
            self.tool_error(f"{filename}: is a directory")
            return
        except Exception as e:
            self.tool_error(f"{filename}: {e}")
            return

    def read_text(self, filename, silent=False):
        if is_media_file(filename):
            return self.read_image(filename)

        try:
            with safe_open(str(filename), "r") as f:
                return f.read()
        except FileNotFoundError:
            if not silent:
                self.tool_error(f"{filename}: file not found error")
            return
        except IsADirectoryError:
            if not silent:
                self.tool_error(f"{filename}: is a directory")
            return
        except OSError as err:
            if not silent:
                self.tool_error(f"{filename}: unable to read: {err}")
            return
        except (UnicodeError, ValueError) as e:
            # ValueError is raised by decoding.safe_open / smart_read when
            # charset_normalizer cannot determine an encoding (e.g. binary
            # files like .git/objects/pack/*.rev). Treat it like a decode
            # error so callers such as /add can skip the file gracefully
            # instead of crashing the session.
            if not silent:
                self.tool_error(f"{filename}: {e}")
                self.tool_error("Use --encoding to set the unicode encoding.")
            return

    def _detect_newline(self, filename):
        try:
            with safe_open(filename, "rb") as f:
                chunk = f.read(1024)
                if b"\r\n" in chunk:
                    return "\r\n"
                elif b"\n" in chunk:
                    return "\n"
        except (FileNotFoundError, IsADirectoryError):
            pass  # File doesn't exist or is a directory, will use default
        return None

    def write_text(self, filename, content, max_retries=5, initial_delay=0.1):
        """
        Writes content to a file, retrying with progressive backoff if the file is locked.

        :param filename: Path to the file to write.
        :param content: Content to write to the file.
        :param max_retries: Maximum number of retries if a file lock is encountered.
        :param initial_delay: Initial delay (in seconds) before the first retry.
        """
        if self.dry_run:
            return

        newline = self.newline
        if self.line_endings == "preserve":
            newline = self._detect_newline(filename) or self.newline

        # Content that already carries CRLF must not be translated again,
        # which would double the carriage returns on Windows.
        # ``None`` is the platform default, which is CRLF on Windows, so it
        # must be handled alongside an explicit CRLF target.
        if newline in (None, "\r\n") and "\r\n" in content:
            newline = ""

        delay = initial_delay
        for attempt in range(max_retries):
            try:
                with safe_open(str(filename), "w", newline=newline) as f:
                    f.write(content)
                return  # Successfully wrote the file
            except PermissionError as err:
                if attempt < max_retries - 1:
                    time.sleep(delay)
                    delay *= 2  # Exponential backoff
                else:
                    self.tool_error(
                        f"Unable to write file {filename} after {max_retries} attempts: {err}"
                    )
                    raise
            except OSError as err:
                self.tool_error(f"Unable to write file {filename}: {err}")
                raise

    def rule(self):
        if self.pretty:
            style = dict(style=self.user_input_color) if self.user_input_color else dict()
            self.console.rule(**style)
        else:
            print()

    def interrupt_input(self):
        if self.coder:
            coder = self.coder()
            if coder and hasattr(coder, "interrupt_event"):
                coder.interrupt_event.set()
        if self.output_task and not self.output_task.done():
            self.output_task.cancel()

        if self.prompt_session and self.prompt_session.app:
            # Store any partial input before interrupting
            self.placeholder = self.prompt_session.app.current_buffer.text
            self.interrupted = True

            try:
                self.prompt_session.app.exit()
            finally:
                pass
        else:
            if self.interruptible_input is not None:
                # Interrupt the dumb terminal input
                self.interruptible_input.interrupt()
            else:
                # Give the user some feedback (this happens on Windows
                # until someone extends InterruptibleInput to work
                # there)
                print("Warning: Interrupting input does not work in dumb terminal mode (yet!).")

    def reject_outstanding_confirmations(self):
        """Reject all outstanding confirmation dialogs."""
        # This method is now a no-op since we removed the confirmation_future logic
        pass

    def get_coder(self):
        coder = self.coder() if self.coder else None
        return coder

    async def recreate_input(self, future=None):
        if not coroutines.is_active(self.input_task):
            coder = self.get_coder()

            if coder:
                self.input_task = asyncio.create_task(coder.get_input())
                await asyncio.sleep(0)
            else:
                self.input_task = asyncio.create_task(self.get_input(None, [], [], []))
                await asyncio.sleep(0)

    async def get_input(
        self,
        root,
        rel_fnames,
        addable_rel_fnames,
        commands,
        abs_read_only_fnames=None,
        abs_read_only_stubs_fnames=None,
        edit_format=None,
        **kwargs,
    ):
        self.rule()
        if commands.last_command_show_notification:
            self.notify_user_input_required()

        rel_fnames = list(rel_fnames)
        show = ""
        if rel_fnames:
            rel_read_only_fnames = [
                get_rel_fname(fname, root) for fname in abs_read_only_fnames or []
            ]
            rel_read_only_stubs_fnames = [
                get_rel_fname(fname, root) for fname in abs_read_only_stubs_fnames or []
            ]
            show = self.format_files_for_input(
                rel_fnames, rel_read_only_fnames, rel_read_only_stubs_fnames
            )

        prompt_prefix = ""

        if edit_format:
            prompt_prefix += edit_format
        if self.multiline_mode:
            prompt_prefix += (" " if edit_format else "") + "multi"
        prompt_prefix += "> "

        show += prompt_prefix
        self.prompt_prefix = prompt_prefix

        inp = ""
        multiline_input = False

        style = self._get_style()

        completer_instance = ThreadedCompleter(
            AutoCompleter(
                root,
                rel_fnames,
                addable_rel_fnames,
                commands,
                self.encoding,
                abs_read_only_fnames=(abs_read_only_fnames or set())
                | (abs_read_only_stubs_fnames or set()),
            )
        )

        def suspend_to_bg(event):
            """Suspend currently running application."""
            event.app.suspend_to_background()

        kb = KeyBindings()

        @kb.add(Keys.ControlZ, filter=Condition(lambda: hasattr(signal, "SIGTSTP")))
        def _(event):
            "Suspend to background with ctrl-z"
            suspend_to_bg(event)

        @kb.add("c-space")
        def _(event):
            """Ignore Ctrl when pressing space bar"""
            event.current_buffer.insert_text(" ")

        @kb.add(" ")
        def _(event):
            """Insert one space, but not a second at a subcommand boundary."""
            text = event.current_buffer.text
            check_boundary = getattr(commands, "at_subcommand_boundary", None)
            if text.endswith(" ") and check_boundary and check_boundary(text):
                event.current_buffer.start_completion(select_first=False)
                return

            event.current_buffer.insert_text(" ")

        @kb.add("c-up")
        def _(event):
            "Navigate backward through history"
            event.current_buffer.history_backward()

        @kb.add("c-down")
        def _(event):
            "Navigate forward through history"
            event.current_buffer.history_forward()

        @kb.add("c-x", "c-e")
        def _(event):
            "Edit current input in external editor (like Bash)"
            buffer = event.current_buffer
            current_text = buffer.text

            # Open the editor with the current text
            edited_text = pipe_editor(input_data=current_text, suffix="md")

            # Replace the buffer with the edited text, strip any trailing newlines
            buffer.text = edited_text.rstrip("\n")

            # Move cursor to the end of the text
            buffer.cursor_position = len(buffer.text)

        @kb.add("c-t", filter=Condition(lambda: self.fzf_available))
        def _(event):
            "Fuzzy find files to add to the chat"
            buffer = event.current_buffer
            if not buffer.text.strip().startswith("/add "):
                return

            files = run_fzf(addable_rel_fnames, multi=True)
            if files:
                buffer.text = "/add " + " ".join(files)
                buffer.cursor_position = len(buffer.text)

        @kb.add("c-r", filter=Condition(lambda: self.fzf_available))
        def _(event):
            "Fuzzy search in history and paste it in the prompt"
            buffer = event.current_buffer
            history_lines = self.get_input_history()
            selected_lines = run_fzf(history_lines)
            if selected_lines:
                buffer.text = "".join(selected_lines)
                buffer.cursor_position = len(buffer.text)

        @kb.add("enter", eager=True, filter=~is_searching)
        def _(event):
            "Handle Enter key press"
            if self.multiline_mode and not (
                self.editingmode == EditingMode.VI
                and event.app.vi_state.input_mode == InputMode.NAVIGATION
            ):
                # In multiline mode and if not in vi-mode or vi navigation/normal mode,
                # Enter adds a newline
                event.current_buffer.insert_text("\n")
            else:
                # In normal mode, Enter submits
                event.current_buffer.validate_and_handle()

        @kb.add("escape", "enter", eager=True, filter=~is_searching)  # This is Alt+Enter
        def _(event):
            "Handle Alt+Enter key press"
            if self.multiline_mode:
                # In multiline mode, Alt+Enter submits
                event.current_buffer.validate_and_handle()
            else:
                # In normal mode, Alt+Enter adds a newline
                event.current_buffer.insert_text("\n")

        while True:
            if multiline_input:
                show = self.prompt_prefix

            try:
                self.interrupted = False
                if not multiline_input:
                    if self.file_watcher:
                        self.file_watcher.start()

                        # The catch-up scan may have found files changed while the
                        # watcher was stopped; handle them before prompting.
                        if self.file_watcher.changed_files:
                            return self.file_watcher.process_changes()

                    if self.clipboard_watcher:
                        self.clipboard_watcher.start()

                if self.prompt_session:
                    # Use placeholder if set, then clear it
                    default = self.placeholder or ""
                    self.placeholder = None

                    def get_continuation(width, line_number, is_soft_wrap):
                        return self.prompt_prefix

                    line = await self.prompt_session.prompt_async(
                        show,
                        default=default,
                        completer=completer_instance,
                        reserve_space_for_menu=4,
                        complete_style=CompleteStyle.MULTI_COLUMN,
                        style=style,
                        key_bindings=kb,
                        complete_while_typing=True,
                        prompt_continuation=get_continuation,
                    )
                else:
                    try:
                        self.interruptible_input = InterruptibleInput()
                    except RuntimeError:
                        # Fallback to non-interruptible input (Windows ...)
                        line = await asyncio.get_event_loop().run_in_executor(None, input, show)

                    if self.interruptible_input:
                        try:
                            line = await asyncio.get_event_loop().run_in_executor(
                                None, self.interruptible_input.input, show
                            )
                        except InterruptedError:
                            self.interrupted = True
                            line = ""
                        finally:
                            self.interruptible_input.close()
                            self.interruptible_input = None

                # Check if we were interrupted by a file change
                if self.interrupted:
                    line = line or ""
                    if self.file_watcher:
                        cmd = self.file_watcher.process_changes()
                        return cmd

            except EOFError:
                coder = self.get_coder()

                if coder:
                    await coder.commands.execute("exit", "")
                    return ""
                else:
                    raise SystemExit

            except KeyboardInterrupt:
                self.console.print()
                return ""
            except UnicodeEncodeError as err:
                self.tool_error(str(err))
                return ""
            except Exception as err:
                try:
                    self.prompt_session.app.exit()
                except Exception:
                    pass

                import traceback

                self.tool_error(str(err))
                self.tool_error(traceback.format_exc())
                return ""
            finally:
                if self.file_watcher:
                    self.file_watcher.stop()
                if self.clipboard_watcher:
                    self.clipboard_watcher.stop()

            line = line or ""

            if line.strip("\r\n") and not multiline_input:
                stripped = line.strip("\r\n")
                if stripped == "{":
                    multiline_input = True
                    multiline_tag = None
                    inp += ""
                elif stripped[0] == "{":
                    # Extract tag if it exists (only alphanumeric chars)
                    tag = "".join(c for c in stripped[1:] if c.isalnum())
                    if stripped == "{" + tag:
                        multiline_input = True
                        multiline_tag = tag
                        inp += ""
                    else:
                        inp = line
                        break
                else:
                    inp = line
                    break
                continue
            elif multiline_input and line.strip():
                if multiline_tag:
                    # Check if line is exactly "tag}"
                    if line.strip("\r\n") == f"{multiline_tag}}}":
                        break
                    else:
                        inp += line + "\n"
                # Check if line is exactly "}"
                elif line.strip("\r\n") == "}":
                    break
                else:
                    inp += line + "\n"
            elif multiline_input:
                inp += line + "\n"
            else:
                inp = line
                break

        self.user_input(inp)
        return inp

    async def stop_input_task(self):
        if self.input_task:
            input_task = self.input_task
            self.input_task = None
            try:
                if input_task:
                    input_task.cancel()
                    await input_task
            except (
                asyncio.CancelledError,
                Exception,
                EOFError,
                IndexError,
                RuntimeError,
                SystemExit,
                SwitchCoderSignal,
            ):
                pass

    async def stop_output_task(self):
        if self.output_task:
            output_task = self.output_task
            self.output_task = None
            try:
                if output_task:
                    output_task.cancel()
                    await output_task
            except (
                asyncio.CancelledError,
                EOFError,
                ReloadProgramSignal,
                SystemExit,
                SwitchCoderSignal,
            ):
                pass
            except (
                Exception,
                IndexError,
                RuntimeError,
            ):
                import traceback

                traceback_str = traceback.format_exc()
                update_error_prefix(traceback_str)
                update_error_prefix(str(output_task))
                pass

    async def stop_task_streams(self):
        input_task = asyncio.create_task(self.stop_input_task())
        output_task = asyncio.create_task(self.stop_output_task())

        await asyncio.wait([input_task, output_task], return_when=asyncio.ALL_COMPLETED)

    def _timestamp_prefix(self):
        """Return the formatted timestamp prefix, or empty string when disabled."""
        if not self.timestamps:
            return ""

        try:
            return datetime.now().strftime(self.timestamp_format)
        except (ValueError, TypeError):
            # Invalid strftime format: fall back to ISO 8601.
            return datetime.now().isoformat(timespec="seconds")

    def add_to_input_history(self, inp):
        if not self.input_history_file:
            return
        try:
            timestamp = self._timestamp_prefix()
            if timestamp:
                inp = f"{timestamp} {inp}"
            FileHistory(self.input_history_file).append_string(inp)
            # Also add to the in-memory history if it exists
            if self.prompt_session and self.prompt_session.history:
                self.prompt_session.history.append_string(inp)
        except OSError as err:
            self.tool_warning(f"Unable to write to input history file: {err}")

    def get_input_history(self):
        if not self.input_history_file:
            return []

        fh = FileHistory(self.input_history_file)
        return list(fh.load_history_strings())

    def display_user_input(self, inp):
        if self.pretty and self.user_input_color:
            style = dict(style=self.user_input_color)
        else:
            style = dict()

        timestamp = self._timestamp_prefix()
        if timestamp:
            hist = f"{timestamp}{hist}"
        if (
            len(inp) <= 1
            or not self.confirmation_in_progress_event.is_set()
            or self.get_confirmation_acknowledgement()
        ):
            return

        self.log_user_input(inp)

    def log_user_input(self, inp):
        """Append one prompt to the chat history without confirmation gating."""
        prefix = "####"
        if inp:
            hist = inp.splitlines()
        else:
            hist = ["<blank>"]

        hist = f"  \n{prefix} ".join(hist)

        hist = f"""
{prefix} {hist}"""
        timestamp = self._timestamp_prefix()
        if timestamp:
            hist = f"{timestamp}{hist}"
        self._write_chat_history(hist, linebreak=True)

    def user_input(self, inp, log_only=True):
        """Log the user's input to the chat history.

        Called for every prompt the coder processes. ``log_only=False``
        additionally echoes the text to the terminal, for input that was not
        typed at the live prompt (e.g. answers to confirmation questions).
        """
        if not inp:
            return

        if not log_only:
            style = dict()
            if self.pretty and self.user_input_color:
                style["style"] = self.user_input_color
            self.console.print(inp, **style)

        self.log_user_input(inp)

    def ai_output(self, content):
        """Append the assistant's response to the chat history transcript.

        On-screen rendering happens via assistant_output / stream_output; this
        only records the exchange in the on-disk transcript.
        """
        if not content:
            return

        timestamp = self._timestamp_prefix()
        if timestamp:
            content = f"{timestamp}\n{content}"

        self.append_chat_history(content, linebreak=True, blockquote=True)

    async def confirm_ask(
        self,
        *args,
        **kwargs,
    ):
        self.confirmation_in_progress_event.clear()  # Confirmation is in progress

        try:
            return await self._confirm_ask(*args, **kwargs)
        except KeyboardInterrupt:
            # Re-raise KeyboardInterrupt to allow it to propagate
            raise
        finally:
            self.confirmation_in_progress_event.set()  # Confirmation finished

    async def _confirm_ask(
        self,
        question,
        default="y",
        subject=None,
        explicit_yes_required=False,
        group=None,
        group_response=None,
        allow_never=False,
        allow_tweak=False,
        acknowledge=False,
        **kwargs,
    ):
        self.num_user_asks += 1

        question_id = (question, subject)

        try:
            if question_id in self.never_prompts:
                return False

            if group and not group.show_group:
                group = None
            if group:
                allow_never = True

            valid_responses = ["yes", "no", "skip", "all"]
            options = " (Y)es/(N)o"

            if allow_tweak:
                valid_responses.append("tweak")
                options += "/(T)weak"
            if group or group_response:
                if not explicit_yes_required or group_response:
                    options += "/(A)ll"
                options += "/(S)kip all"
            if allow_never:
                options += "/(D)on't ask again"
                valid_responses.append("don't")

            if default.lower().startswith("y"):
                question += options + " [Yes]: "
            elif default.lower().startswith("n"):
                question += options + " [No]: "
            else:
                question += options + f" [{default}]: "

            if subject:
                self.tool_output()
                if "\n" in subject:
                    lines = subject.splitlines()
                    max_length = max(len(line) for line in lines)
                    padded_lines = [line.ljust(max_length) for line in lines]
                    padded_subject = "\n".join(padded_lines)
                    self.tool_output(padded_subject, bold=True)
                else:
                    self.tool_output(subject, bold=True)

            approvals = kwargs.get("approvals")

            if approvals is None:
                approvals = getattr(self, "approvals", None)

            if approvals is not None:
                auto_yes = approvals.auto_confirm(explicit=explicit_yes_required)
            else:
                auto_yes = self.yes is True and not explicit_yes_required

            if auto_yes:
                res = "y"
            elif group_response and group_response in self.group_responses:
                return self.group_responses[group_response]
            elif group and group.preference:
                res = group.preference
                self.user_input(f"{question} - {res}", log_only=False)
            else:
                # Ring the bell if needed
                self.notify_user_input_required()
                self.ring_bell()
                self.start_spinner("Awaiting Confirmation...", False)

                while True:
                    try:
                        if self.prompt_session:
                            if (
                                getattr(
                                    getattr(self.prompt_session, "app", None), "_is_running", False
                                )
                                is True
                            ):
                                return True
                            # Call prompt_async directly instead of using input_task
                            # This allows KeyboardInterrupt to propagate properly
                            res = await self.prompt_session.prompt_async(question)
                        else:
                            res = await asyncio.get_event_loop().run_in_executor(
                                None, input, question
                            )

                    except EOFError:
                        # Treat EOF (Ctrl+D) as if the user pressed Enter
                        res = default
                        break
                    except asyncio.CancelledError:
                        return False

                    if not res:
                        res = default
                        break
                    res = res.lower()
                    good = any(valid_response.startswith(res) for valid_response in valid_responses)

                    if good:
                        if not acknowledge and not self.linear:
                            self.set_confirmation_acknowledgement()
                        self.start_spinner(self.last_spinner_text)
                        break

                    error_message = f"Please answer with one of: {', '.join(valid_responses)}"
                    self.tool_error(error_message)

            res = res.lower()[0]

            if res == "d" and allow_never:
                self.never_prompts.add(question_id)
                hist = f"{question.strip()} {res}"
                self.append_chat_history(hist, linebreak=True, blockquote=True)
                return False

            if res == "t":
                return "tweak"

            if explicit_yes_required and not group_response:
                is_yes = res == "y"
            else:
                is_yes = res in ("y", "a")

            is_all = res == "a" and (
                (group is not None and not explicit_yes_required) or group_response
            )
            is_skip = res == "s" and (group is not None or group_response)

            if group:
                if is_all and not explicit_yes_required:
                    group.preference = "all"
                elif is_skip:
                    group.preference = "skip"

            hist = f"{question.strip()} {res}"
            self.append_chat_history(hist, linebreak=True, blockquote=True)
        except asyncio.CancelledError:
            return False
        finally:
            pass

        if group_response and (is_all or is_skip):
            self.group_responses[group_response] = is_yes

        return is_yes

    @restore_multiline
    def prompt_ask(self, question, default="", subject=None):
        self.num_user_asks += 1

        # Ring the bell if needed
        self.ring_bell()

        if subject:
            self.tool_output()
            self.tool_output(subject, bold=True)

        style = self._get_style()

        if self.yes is True:
            res = "yes"
        elif self.yes is False:
            res = "no"
        else:
            try:
                if self.prompt_session:
                    res = self.prompt_session.prompt(
                        question + " ",
                        default=default,
                        style=style,
                        complete_while_typing=True,
                    )
                else:
                    res = input(question + " ")
            except EOFError:
                # Treat EOF (Ctrl+D) as if the user pressed Enter
                res = default

        hist = f"{question.strip()} {res.strip()}"
        self.append_chat_history(hist, linebreak=True, blockquote=True)
        if self.yes in (True, False):
            self.tool_output(hist)

        return res

    def _tool_message(self, message="", strip=True, color=None, **kwargs):
        if message.strip():
            if "\n" in message:
                for line in message.splitlines():
                    self.append_chat_history(line, linebreak=True, blockquote=True, strip=strip)
            else:
                hist = message.strip() if strip else message
                self.append_chat_history(hist, linebreak=True, blockquote=True)

        if not isinstance(message, Text):
            message = Text(message)

        style = dict()
        if self.pretty:
            if color:
                style["color"] = ensure_hash_prefix(color)

        style = RichStyle(**style)

        try:
            self.stream_print(message, style=style, **kwargs)
        except UnicodeEncodeError:
            # Fallback to ASCII-safe output
            if isinstance(message, Text):
                message = message.plain
            message = str(message).encode("ascii", errors="replace").decode("ascii")
            self.stream_print(message, style=style, **kwargs)

    def format_json_in_string(self, text):
        if not isinstance(text, str):
            return text

        def replace_json(match):
            full_match = match.group(0)
            try:
                # Try to parse as a python literal (e.g. b'{...}')
                try:
                    parsed = ast.literal_eval(full_match)
                    if isinstance(parsed, bytes):
                        parsed = parsed.decode("utf-8", errors="ignore")
                    if isinstance(parsed, str):
                        data = json.loads(parsed, strict=False)
                        return "\n" + json.dumps(data, indent=2) + "\n"
                except (ValueError, SyntaxError, json.JSONDecodeError):
                    pass
            except Exception:
                pass
            return full_match

        # Match b'{...}', b"[...]", '{...}', "[...]"
        # Handle escaped quotes with (?<!\\)
        try:
            new_text = re.sub(r"b?(['\"])([\{\[].*?)(?<!\\)\1", replace_json, text, flags=re.DOTALL)
            return new_text
        except Exception:
            pass

        return text

    def tool_success(self, message="", strip=True, **kwargs):
        self._tool_message(message, strip, self.user_input_color, **kwargs)

    def tool_error(self, message="", strip=True, **kwargs):
        # import traceback
        # traceback.print_stack()

        self.num_error_outputs += 1
        message = self.format_json_in_string(message)
        self._tool_message(message, strip, self.tool_error_color, **kwargs)

    def tool_warning(self, message="", strip=True, **kwargs):
        self._tool_message(message, strip, self.tool_warning_color, **kwargs)

    def tool_output(self, *messages, log_only=False, bold=False, type=None, **kwargs):
        if messages:
            hist = " ".join(messages)
            hist = f"{hist.strip()}"
            self.append_chat_history(hist, linebreak=True, blockquote=True)

        if log_only:
            return

        messages = list(map(lambda message: self.escape(message), messages))
        style = dict()
        if self.pretty:
            if self.tool_output_color:
                style["color"] = ensure_hash_prefix(self.tool_output_color)
            # if bold:
            #     style["bold"] = True

        style = RichStyle(**style)

        self.stream_print(*messages, style=style, **kwargs)

    def emit(self, event, **kwargs):
        """Structured GUI event, for front ends that render richer state than text.

        ``event`` is an ACP-style ``session/update`` payload (see
        ``cecli.helpers.server.acp.events``). Terminal output already renders
        the same information as text, so this is a no-op here; the ACP adapter
        forwards events to its client.
        """
        pass

    def focus_agent(self, agent_uuid, **kwargs):
        """Switch the foreground transcript to this agent, for GUI front ends.

        Terminal UIs switch their own container directly, so this is a no-op
        here; the ACP adapter overrides it.
        """
        pass

    def tool_call_event(self, tool_call_id, status, **kwargs):
        """Structured tool call progress, for front ends that render tool calls natively.

        ``status`` is "pending" when a call is announced (with ``name`` and
        ``arguments``), "in_progress" when it starts running, and "completed"
        once its ``result`` is known. Terminal output already shows tool panels,
        so this is a no-op here; the ACP adapter overrides it.
        """
        pass

    def subagent_event(self, agent_uuid, event, **kwargs):
        """Sub-agent lifecycle, for front ends that show each sub-agent separately.

        ``event`` is "created" (with ``parent_uuid``, ``name``, ``description``
        and ``root``), "running" when the sub-agent starts working, "idle" when
        it stops (with ``stop_reason``: "end_turn", "cancelled" or "error", and
        ``error``), "message" when an agent sends it a message (with
        ``sender_uuid`` and ``text``), and "removed" once it is reaped. Output
        already carries each agent's ``coder_uuid``, so this is a no-op here;
        the ACP adapter overrides it.
        """
        pass

    def escape(self, text):
        """Formats valid Rich tags and prints invalid ones as literal text using a single regex pass."""

        # 1. Escape everything initially using Rich's built-in function
        escaped_text = escape(text)

        if text == escaped_text:
            return Text(text)

        # 2. Un-escape ONLY the valid opening tags
        # Replaces '\[style]' with '[style]'
        unescaped_text = self.__class__.VALID_OPEN_TAG_PATTERN.sub(
            lambda m: f"[{m.group(1)}]", escaped_text
        )

        # 3. Un-escape ONLY the valid closing tags (handles both [/style] and [/] formats)
        # Replaces '\[/style]' or '\[/]' with '[/]'
        final_text = self.__class__.VALID_CLOSE_TAG_PATTERN.sub(r"[/]", unescaped_text)

        # 4. Print the result
        return Text(final_text)

    def profile(self, *messages, start=False):
        if not self.verbose:
            return

        now = time.time()
        message_str = " ".join(map(str, messages))

        # Treat uninitialized as an implicit start.
        if start or self.profile_start_time is None:
            self.profile_start_time = now
            self.stream_print(f"PROFILE: {message_str}")
        else:
            total_elapsed = now - self.profile_start_time
            last_elapsed = now - self.profile_last_time
            output_message = (
                f"PROFILE: [+{last_elapsed:6.2f}s] {message_str} (total {total_elapsed:.2f}s)"
            )
            self.stream_print(output_message)

        self.profile_last_time = now

    def assistant_output(self, message, pretty=None, **kwargs):
        if not message:
            return

        show_resp = message

        # Coder will force pretty off if fence is not triple-backticks
        if pretty is None:
            pretty = self.pretty

        if pretty and self.render_markdown_enabled:
            from cecli.mdstream import NoInsetMarkdown

            mdargs = dict(code_theme=self.code_theme)
            if self.assistant_output_color:
                mdargs["style"] = self.assistant_output_color

            self.stream_print(NoInsetMarkdown(message or "(empty response)", **mdargs), **kwargs)
            return

        show_resp = Text(message or "(empty response)")

        self.stream_print(show_resp, **kwargs)

    def render_markdown(self, text):
        output = StringIO()
        console = Console(file=output, force_terminal=True, color_system="truecolor")
        md = Markdown(text, style=self.assistant_output_color or "none", code_theme=self.code_theme)
        console.print(md)
        return output.getvalue()

    def get_assistant_mdstream(self):
        """Return a streaming markdown renderer for assistant output."""

        from cecli.mdstream import MarkdownStream

        mdargs = dict(code_theme=self.code_theme)
        if self.assistant_output_color:
            mdargs["style"] = self.assistant_output_color

        return MarkdownStream(mdargs=mdargs)

    def stream_output(self, text, final=False, **kwargs):
        """
        Stream output using Rich console to respect pretty print settings.
        This preserves formatting, colors, and other Rich features during streaming.
        """
        # Initialize buffer if not exists
        if not hasattr(self, "_stream_buffer"):
            self._stream_buffer = ""

        # Initialize buffer if not exists
        if not hasattr(self, "_stream_line_count"):
            self._stream_line_count = 0

        self._stream_buffer += text

        # Process the buffer to find complete lines
        lines = self._stream_buffer.split("\n")
        complete_lines = []
        incomplete_line = ""
        output = ""

        lines = self.remove_consecutive_empty_strings(lines)
        needs_new_line = False if len(lines) == 2 and lines[0] and not lines[-1] else True

        if len(lines) > 1 or final:
            # All lines except the last one are complete
            complete_lines = lines[:-1] if not final else lines
            incomplete_line = lines[-1] if not final else ""
            last_index = len(complete_lines) - 1

            for index, complete_line in enumerate(complete_lines):
                output += complete_line
                output += "\n" if needs_new_line and index != last_index else ""
                self._stream_line_count += 1

            self._stream_buffer = incomplete_line

        should_print = False
        should_reset = False

        if not final:
            if len(lines) > 1:
                should_print = True
        else:
            # Ensure any remaining buffered content is printed using the full response
            should_print = True
            should_reset = True

        if should_print:
            try:
                self.console.print(
                    Text.from_ansi(output) if self.has_ansi_codes(output) else output
                )
            except Exception as e:
                if self.verbose:
                    print(e)

                self.console.print(
                    (Text.from_ansi(output)) if self.has_ansi_codes(output) else output,
                    markup=False,
                )

        if should_reset:
            self.reset_streaming_response()

    def remove_consecutive_empty_strings(self, string_list):
        new_list = []
        first_item = True

        for item in string_list:
            if first_item or item != "" or (new_list and new_list[-1] != ""):
                first_item = False
                new_list.append(item)

        return new_list

    def has_ansi_codes(self, s: str) -> bool:
        """Check if a string contains the ANSI escape character."""
        return "\x1b" in s

    def reset_streaming_response(self, **kwargs):
        self._stream_buffer = ""
        self._stream_line_count = 0

    def stream_print(self, *messages, **kwargs):
        kwargs.pop("coder_uuid", None)
        kwargs.pop("type", None)

        with self.console.capture() as capture:
            self.console.print(*messages, **kwargs)
        capture_text = capture.get()
        self.stream_output(capture_text, final=False)

    def set_placeholder(self, placeholder):
        """Set a one-time placeholder text for the next input prompt."""
        self.placeholder = placeholder

    def print(self, message=""):
        print(message)

    def llm_started(self):
        """Mark that the LLM has started processing, so we should ring the bell on next input"""
        self.bell_on_next_input = True

    def get_default_notification_command(self, bell=True):
        """Return a command that triggers a notification, optionally with a bell."""
        import platform
        import shutil

        system = platform.system()

        # 1. Define the Bell component
        if system == "Windows":
            bell_cmd = "powershell -c [Console]::Beep(1000, 200)"
        elif system == "Darwin":
            bell_cmd = "osascript -e 'beep'"
        else:  # Linux/Unix
            bell_cmd = "tput bel" if shutil.which("tput") else "echo -e '\\a'"

        # 2. Define the Notification component
        notif_cmd = None
        if self.notifications:
            if system == "Darwin":
                if shutil.which("terminal-notifier"):
                    notif_cmd = (
                        f"terminal-notifier -title 'cecli' -message '{NOTIFICATION_MESSAGE}'"
                    )
                else:
                    notif_cmd = f'osascript -e \'display notification "{NOTIFICATION_MESSAGE}" with title "cecli"\''

            elif system == "Linux":
                for cmd in ["notify-send", "zenity"]:
                    if shutil.which(cmd):
                        if cmd == "notify-send":
                            notif_cmd = f"notify-send 'cecli' '{NOTIFICATION_MESSAGE}'"
                        elif cmd == "zenity":
                            notif_cmd = f"zenity --notification --text='{NOTIFICATION_MESSAGE}'"
                        break

            elif system == "Windows":
                ps_body = (
                    ' "try {{ Add-Type -AssemblyName System.Runtime.WindowsRuntime; $null ='
                    " [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications,"
                    " ContentType = WindowsRuntime] }} catch {{}}; "
                    "$template ="
                    " [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent"
                    "([Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
                    "$toastXml = $template.GetXml(); "
                    "$toastXml.GetElementsByTagName('text')[0].AppendChild"
                    "($template.CreateTextNode('cecli')) > $null; "
                    "$toastXml.GetElementsByTagName('text')[1].AppendChild"
                    f"($template.CreateTextNode('{NOTIFICATION_MESSAGE}')) > $null; "
                    "$toast = [Windows.UI.Notifications.ToastNotification]::new($toastXml); "
                    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('cecli')"
                    '.Show($toast)"'
                )
                notif_cmd = f"powershell -WindowStyle Hidden -Command {ps_body}"

        # 3. Concatenate them based on bell preference
        if notif_cmd:
            if bell:
                # Using ';' as a command separator works for both shell=True on Unix and Windows
                return f"{bell_cmd} ; {notif_cmd}"
            return notif_cmd

        # Fallback if no notification tool is found
        if bell:
            return bell_cmd

        return None

    def _send_notification(self):
        # Cooldown to prevent notification spam
        current_time = time.time()
        if current_time - self.last_notification_time < 2:  # 2-second cooldown
            return
        self.last_notification_time = current_time

        if self.notifications_command:
            try:
                # Use Popen to run the command in the background without waiting for it
                # and without capturing its output, detaching it from the current terminal session.

                # Determine if this is a terminal bell command that should not be suppressed
                is_bell_cmd = (
                    "\\a" in self.notifications_command
                    or "\a" in self.notifications_command
                    or "bel" in self.notifications_command
                ) and re.search(r"(?:echo|print|tput)", self.notifications_command, re.IGNORECASE)

                kwargs = {
                    "shell": True,
                }

                if not (is_bell_cmd or self.notification_bell):
                    kwargs["stdout"] = subprocess.DEVNULL
                    kwargs["stderr"] = subprocess.DEVNULL

                if platform.system() == "Windows":
                    kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
                else:
                    # For non-Windows systems, start a new session to detach
                    kwargs["start_new_session"] = True

                subprocess.Popen(self.notifications_command, **kwargs)

            except Exception as e:
                self.tool_warning(f"Failed to run notifications command: {e}")
        elif self.notification_bell is not False:
            bell_cmd = self.get_default_notification_command(bell=True)
            if bell_cmd:
                try:
                    kwargs = {
                        "shell": True,
                    }

                    if platform.system() == "Windows":
                        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
                    else:
                        kwargs["start_new_session"] = True

                    subprocess.Popen(bell_cmd, **kwargs)
                except Exception as e:
                    self.tool_warning(f"Failed to run bell command: {e}")

    def notify_user_input_required(self, **kwargs):
        """Send a notification that user input is required."""
        if kwargs.get("is_workflow", False):
            return
        if self.notifications or self.notification_bell or self.custom_notification_command:
            self._send_notification()

    def ring_bell(self, **kwargs):
        """Ring the terminal bell if needed and clear the flag."""
        if kwargs.get("is_workflow", False):
            self.bell_on_next_input = False
            return
        if self.bell_on_next_input:
            if self.notifications or self.notification_bell or self.custom_notification_command:
                self._send_notification()
            self.bell_on_next_input = False

    def toggle_multiline_mode(self):
        """Toggle between normal and multiline input modes"""
        self.multiline_mode = not self.multiline_mode
        if self.multiline_mode:
            self.tool_output(
                "Multiline mode: Enabled. Enter inserts newline, Alt-Enter submits text"
            )
        else:
            self.tool_output(
                "Multiline mode: Disabled. Alt-Enter inserts newline, Enter submits text"
            )

    def append_chat_history(self, text, linebreak=False, blockquote=False, strip=True):
        if (
            not self.confirmation_in_progress_event.is_set()
            or self.get_confirmation_acknowledgement()
        ):
            return

        self._write_chat_history(text, linebreak=linebreak, blockquote=blockquote, strip=strip)

    def _write_chat_history(self, text, linebreak=False, blockquote=False, strip=True):
        if blockquote:
            if strip:
                text = text.strip()
            text = "> " + text
        if linebreak:
            if strip:
                text = text.rstrip()
            text = text + "  \n"
        if not text.endswith("\n"):
            text += "\n"
        if self.chat_history_file is not None:
            try:
                self.chat_history_file.parent.mkdir(parents=True, exist_ok=True)
                with self.chat_history_file.open(
                    "a", encoding=self.encoding or "utf-8", errors="ignore"
                ) as f:
                    f.write(text)
            except (PermissionError, OSError) as err:
                print(f"Warning: Unable to write to chat history file {self.chat_history_file}.")
                print(err)
                self.chat_history_file = None  # Disable further attempts to write

    def format_files_for_input(self, rel_fnames, rel_read_only_fnames, rel_read_only_stubs_fnames):
        # Optimization for large number of files
        total_files = (
            len(rel_fnames)
            + len(rel_read_only_fnames or [])
            + len(rel_read_only_stubs_fnames or [])
        )

        # For very large numbers of files, use a summary display
        if total_files > 50:
            read_only_count = len(rel_read_only_fnames or [])
            stub_file_count = len(rel_read_only_stubs_fnames or [])
            editable_count = len([f for f in rel_fnames if f not in (rel_read_only_fnames or [])])

            summary = f"{editable_count} editable file(s)"
            if read_only_count > 0:
                summary += f", {read_only_count} read-only file(s)"
            if stub_file_count > 0:
                summary += f", {stub_file_count} stub file(s)"
            summary += " (use /ls to list all files)\n"
            return summary

        # Original implementation for reasonable number of files
        if not self.pretty:
            lines = []
            # Handle regular read-only files
            for fname in sorted(rel_read_only_fnames or []):
                lines.append(f"{fname} (read only)")
            # Handle stub files separately
            for fname in sorted(rel_read_only_stubs_fnames or []):
                lines.append(f"{fname} (read only stub)")
            # Handle editable files
            for fname in sorted(rel_fnames):
                if fname not in rel_read_only_fnames and fname not in rel_read_only_stubs_fnames:
                    lines.append(fname)
            return "\n".join(lines) + "\n"

        output = StringIO()
        console = Console(file=output, force_terminal=False, markup=False)

        # Handle read-only files
        if rel_read_only_fnames or rel_read_only_stubs_fnames:
            ro_paths = []
            # Regular read-only files
            for rel_path in sorted(rel_read_only_fnames or []):
                abs_path = os.path.abspath(os.path.join(self.root, rel_path))
                ro_paths.append(abs_path if len(abs_path) < len(rel_path) else rel_path)
            # Stub files with (stub) marker
            for rel_path in sorted(rel_read_only_stubs_fnames or []):
                abs_path = os.path.abspath(os.path.join(self.root, rel_path))
                path = abs_path if len(abs_path) < len(rel_path) else rel_path
                ro_paths.append(f"{path} (stub)")

            if ro_paths:
                files_with_label = ["Readonly:"] + ro_paths
                read_only_output = StringIO()
                Console(file=read_only_output, force_terminal=False).print(
                    Columns(files_with_label)
                )
                read_only_lines = read_only_output.getvalue().splitlines()
                console.print(Columns(files_with_label))

        # Handle editable files
        editable_files = [
            f
            for f in sorted(rel_fnames)
            if f not in rel_read_only_fnames and f not in rel_read_only_stubs_fnames
        ]
        if editable_files:
            files_with_label = editable_files
            if rel_read_only_fnames or rel_read_only_stubs_fnames:
                files_with_label = ["Editable:"] + editable_files
                editable_output = StringIO()
                Console(file=editable_output, force_terminal=False).print(Columns(files_with_label))
                editable_lines = editable_output.getvalue().splitlines()
                if len(read_only_lines) > 1 or len(editable_lines) > 1:
                    console.print()
            console.print(Columns(files_with_label))
        return output.getvalue()


def get_rel_fname(fname, root):
    try:
        return os.path.relpath(fname, root)
    except ValueError:
        return fname
