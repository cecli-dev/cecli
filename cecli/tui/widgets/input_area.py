"""Input widget for cecli TUI."""

from prompt_toolkit.history import FileHistory
from textual.message import Message
from textual.widgets import TextArea

from cecli.helpers.completion import find_at_mention


class InputArea(TextArea):
    """Input widget with autocomplete and history support."""

    class Submit(Message):
        """User submitted the input (Enter key)."""

        def __init__(self, value: str):
            self.value = value
            super().__init__()

    class CompletionRequested(Message):
        """User requested completion (Tab key or auto-trigger)."""

        def __init__(self, text: str):
            self.text = text
            super().__init__()

    class CompletionCycle(Message):
        """User wants to cycle through completions."""

        pass

    class CompletionCyclePrevious(Message):
        """User wants to cycle through completions backwards."""

        pass

    class CompletionAccept(Message):
        """User wants to accept current completion."""

        pass

    class CompletionDismiss(Message):
        """User wants to dismiss completions."""

        pass

    class TextChanged(Message):
        """Text in the input area has changed."""

        def __init__(self, text: str):
            self.text = text
            super().__init__()

    def __init__(self, history_file: str = None, **kwargs):
        """Initialize input area.

        Args:
            history_file: Path to input history file for up/down navigation
        """
        super().__init__(show_line_numbers=False, **kwargs)
        # Note: placeholder is not a constructor argument in some versions of Textual TextArea,
        # but it is a reactive property. We set it here.
        # Check if placeholder was passed in kwargs, if not use default
        # (kwargs are passed to super, so if it WAS passed, it might be handled or ignored depending on version)
        # To be safe, we set it explicitly if not in kwargs, but we can't easily check what super did.
        # We'll just set it.
        # But wait, kwargs might have had it.
        # Let's assume kwargs might handle it or we set it.
        # Actually, let's just set the default if it's empty.
        if not self.placeholder:
            # submit = self.app.get_keys_for("submit")
            newline = self.app.get_keys_for("newline")

            self.placeholder = f"> Type your message... ({newline} for new line)"

        self.files = []
        self.commands = []
        self._completion_active = False

        self._cycling = False
        self._completion_prefix = ""

        # History support - lazy loaded
        self.history_file = history_file
        self._history: list[str] | None = None  # None = not loaded yet
        self._history_index = -1  # -1 = not navigating, 0+ = position in history
        self._saved_input = ""  # Saves current input when navigating history

    @property
    def value(self) -> str:
        """Alias for text property to maintain compatibility."""
        return self.text

    @property
    def completion_prefix(self) -> str:
        return self._completion_prefix

    @property
    def cursor_position(self) -> int:
        """
        Get cursor position as an index (compatibility wrapper).
        Note: This is approximate/incomplete for multi-line but helps compat.
        It returns the offset from start of text.
        """
        # Calculate offset based on cursor_location (row, col)
        # This is expensive, but necessary for compat if used heavily.
        # Or we can just ignore getters if not used.
        # app.py uses `len(input_area.value)` to set it.
        # So it uses setter.
        return 0  # Dummy getter

    @value.setter
    def value(self, new_value: str):
        """Alias for text property to maintain compatibility."""
        self.text = new_value

    @cursor_position.setter
    def cursor_position(self, pos: int):
        """
        Set cursor position (compatibility wrapper).
        If pos is len(text), move to end.
        """
        if pos >= len(self.text):
            # Move cursor to the very end
            lines = self.text.split("\n")
            row = max(0, len(lines) - 1)
            col = len(lines[row])
            self.cursor_location = (row, col)

    @property
    def completion_active(self) -> bool:
        """Whether completion suggestions are currently active."""
        return self._completion_active

    @completion_active.setter
    def completion_active(self, value: bool) -> None:
        """Set completion active state and update CSS class."""
        self._completion_active = value
        if value:
            self.add_class("completion-active")
        else:
            self.remove_class("completion-active")

    def _ensure_history_loaded(self) -> list[str]:
        """Lazily load history on first access.

        Returns history with most recent at the end (index -1).
        """
        if self._history is None:
            self._history = []
            if self.history_file:
                try:
                    # FileHistory returns most recent first, so reverse it
                    self._history = list(
                        reversed(list(FileHistory(self.history_file).load_history_strings()))
                    )
                except (OSError, IOError):
                    pass  # History file doesn't exist yet or can't be read
        return self._history

    def update_autocomplete_data(self, files, commands):
        """Update autocomplete suggestions.

        Args:
            files: List of file paths for autocomplete
            commands: List of command names for autocomplete
        """
        self.files = files
        self.commands = commands

    def save_to_history(self, text: str) -> None:
        """Save input to history file and in-memory list.

        Args:
            text: The input text to save
        """
        # Skip empty, whitespace-only, or very short inputs
        if not text or not text.strip() or len(text.strip()) <= 1:
            return

        # Skip if same as last history entry
        history = self._ensure_history_loaded()
        if history and history[-1] == text:
            return

        # Save to file
        if self.history_file:
            try:
                FileHistory(self.history_file).append_string(text)
            except (OSError, IOError):
                pass

        # Add to in-memory history
        history.append(text)

        # Reset navigation state
        self._history_index = -1
        self._saved_input = ""

    def _history_prev(self) -> None:
        """Navigate to previous (older) history entry."""
        history = self._ensure_history_loaded()
        if not history:
            return

        # Save current input when first entering history
        if self._history_index == -1:
            self._saved_input = self.text
            self._history_index = len(history) - 1
        elif self._history_index > 0:
            self._history_index -= 1
        else:
            return  # Already at oldest

        self.text = history[self._history_index]
        self.cursor_position = len(self.text)  # Will move to end

    def _history_next(self) -> None:
        """Navigate to next (newer) history entry."""
        if self._history_index == -1:
            return  # Not navigating history

        history = self._ensure_history_loaded()
        if self._history_index < len(history) - 1:
            self._history_index += 1
            self.text = history[self._history_index]
        else:
            # Back to current input
            self._history_index = -1
            self.text = self._saved_input

        self.cursor_position = len(self.text)  # Will move to end

    def set_completion_preview(self, text: str):
        self._cycling = True
        self.value = text
        self.cursor_position = len(text)

    def on_key(self, event) -> None:
        """Handle keys for completion and history navigation."""
        if self.disabled:
            return

        # Reset cycling if not a cycle command
        is_cycle = self.app.is_key_for("cycle_forward", event.key) or self.app.is_key_for(
            "cycle_backward", event.key
        )
        if not is_cycle:
            self._cycling = False

        if event.key == "space" and self._blocks_extra_space():
            event.stop()
            event.prevent_default()
            self._cycling = False
            self._completion_prefix = self.text
            self.post_message(self.CompletionRequested(self.text))
            return

        if event.key == "space" and self.completion_active:
            self.completion_active = False
            self.post_message(self.CompletionDismiss())

        if self.app.is_key_for("cancel", event.key) and not self.selected_text:
            # Check for selected text in the output first (SelectableRichLog)
            selected = self.app.get_selected_log_text()
            if selected is not None:
                self.app.copy_to_clipboard(selected)
                event.stop()
                event.prevent_default()
            else:
                event.stop()
                event.prevent_default()
                if self.text.strip():
                    self.save_to_history(self.text)
                self.text = ""

            self.app.clear_selected_log_text()
            return
        elif not _is_modifier_only_key(event.key):
            self.app.clear_selected_log_text()

        if self.app.is_key_for("submit", event.key):
            # Submit message
            event.stop()
            event.prevent_default()
            self.post_message(self.Submit(self.text))
            return

        if self.app.is_key_for("newline", event.key):
            if self.app.get_keys_for("newline") != "enter":
                self.insert("\n")

                current_row, current_col = self.cursor_location
                self.cursor_location = (current_row + 1, 0)

            current_row, current_col = self.cursor_location
            if current_row + 1 >= self.document.line_count:
                self.app.call_later(self.scroll_end, animate=False)

            return

        if self.app.is_key_for("output_up", event.key):
            self.app.action_output_up()
            return

        if self.app.is_key_for("output_down", event.key):
            self.app.action_output_down()
            return

        if self.app.is_key_for("cycle_forward", event.key):
            event.stop()
            event.prevent_default()
            if self.completion_active:
                # Cycle through completions
                self.post_message(self.CompletionCycle())
            else:
                # Request completions
                self.post_message(self.CompletionRequested(self.text))
        elif self.app.is_key_for("cycle_backward", event.key):
            event.stop()
            event.prevent_default()
            if self.completion_active:
                # Cycle through completions
                self.post_message(self.CompletionCyclePrevious())
            else:
                # Request completions
                self.post_message(self.CompletionRequested(self.text))
        elif self.app.is_key_for("stop", event.key) and self.completion_active:
            event.stop()
            event.prevent_default()
            self.post_message(self.CompletionDismiss())
        elif event.key == "up":
            # If on first line, navigate history
            current_row, current_col = self.cursor_location
            if current_row == 0:
                if current_col // self.size.width == 0:
                    event.stop()
                    event.prevent_default()
                    self._history_prev()
        elif event.key == "down":
            # If on last line, navigate history
            current_row, current_col = self.cursor_location
            if current_row == self.document.line_count - 1:
                if self.get_cursor_down_location()[1] == sum(
                    len(s) for s in self.wrapped_document.lines[self.document.line_count - 1]
                ):
                    event.stop()
                    event.prevent_default()
                    self._history_next()
                    self.cursor_location = (0, 0)
        elif self.app.is_key_for("input_start", event.key):
            # Move cursor to start of first line
            event.stop()
            event.prevent_default()
            self.cursor_location = (0, 0)
        elif self.app.is_key_for("input_end", event.key):
            # Move cursor to end of last line
            event.stop()
            event.prevent_default()
            lines = self.text.split("\n")
            row = max(0, len(lines) - 1)
            col = len(lines[row])
            self.cursor_location = (row, col)

    def on_text_area_changed(self, event) -> None:
        """Update completions as user types."""
        # Note: Event name for TextArea change is 'Changed' but handler is on_text_area_changed
        if self.disabled:
            return

        if self._cycling:
            return

        # If user edits text while navigating history, save as new entry to prevent data loss
        # This ensures pressing down arrow won't override their edited message.
        # We detect user edits by comparing against the known history entry:
        # if text matches history[_history_index], it's a programmatic navigation change;
        # otherwise the user has typed something and we save the modified text.
        if self._history_index != -1:
            history = self._ensure_history_loaded()
            is_navigating = (
                self._history_index < len(history) and self.text == history[self._history_index]
            )
            if not is_navigating:
                # exit history navigation so pressing down doesn't override the edited text
                self._history_index = -1
                self._saved_input = ""

        self._completion_prefix = self.text

        # Post TextChanged message for parent to handle
        self.post_message(self.TextChanged(self.text))

        if not self.disabled:
            val = self.text
            possible_path = False

            # Auto-trigger for slash commands, @ symbols, or update existing completions
            words = val.rsplit(maxsplit=1)

            if words:
                last_word = words[-1]
                if "/" in last_word:
                    possible_path = True

            mention_active = find_at_mention(val) is not None
            if val.startswith("/") or mention_active or possible_path or self.completion_active:
                self.post_message(self.CompletionRequested(val))

    def _blocks_extra_space(self) -> bool:
        """Return True when another space would duplicate a command separator."""
        text = self.text
        if not text.endswith(" "):
            return False

        try:
            commands = self.app.worker.coder.commands
        except Exception:
            return False

        check_boundary = getattr(commands, "at_subcommand_boundary", None)
        return bool(check_boundary and check_boundary(text))

    def _refresh_size(self) -> None:
        """Refresh size, clamping cursor to document bounds first.

        Workaround for a Textual bug where undo of a multi-line paste leaves
        cursor_location pointing to a line that no longer exists after undo,
        causing a ValueError when _refresh_size triggers scroll_cursor_visible.
        """
        try:
            doc_line_count = self.document.line_count
            cursor_row, cursor_col = self.cursor_location
            if cursor_row >= doc_line_count:
                clamped_row = max(0, doc_line_count - 1)
                line_text = self.document.get_line(clamped_row)
                clamped_col = min(cursor_col, len(line_text))
                self.cursor_location = (clamped_row, clamped_col)
        except (ValueError, IndexError, AttributeError):
            pass
        super()._refresh_size()


_MODIFIER_ONLY_KEYS = frozenset(
    {
        "left_shift",
        "right_shift",
        "shift",
        "left_control",
        "right_control",
        "ctrl",
        "control",
        "left_alt",
        "right_alt",
        "alt",
        "left_super",
        "right_super",
        "super",
        "left_hyper",
        "right_hyper",
        "hyper",
        "left_meta",
        "right_meta",
        "meta",
        "iso_level3_shift",
        "iso_level5_shift",
        "caps_lock",
        "num_lock",
        "scroll_lock",
    }
)


def _is_modifier_only_key(key: str) -> bool:
    """Return True for standalone modifier/lock keys reported by Kitty protocol."""
    return key in _MODIFIER_ONLY_KEYS
