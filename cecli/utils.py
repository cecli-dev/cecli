import glob
import json
import os
import platform
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

from cecli.dump import dump  # noqa: F401

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tiff", ".webp", ".pdf"}
AUDIO_EXTENSIONS = {
    ".wav",
    ".mp3",
    ".m4a",
    ".aac",
    ".ogg",
    ".opus",
    ".flac",
    ".aiff",
    ".aif",
    ".amr",
    ".wma",
    ".pcm",
}
VIDEO_EXTENSIONS = {
    ".mp4",
    ".m4v",
    ".mov",
    ".webm",
    ".avi",
    ".mkv",
    ".flv",
    ".wmv",
    ".mpeg",
    ".mpg",
    ".3gp",
    ".ogv",
}
DOCUMENT_EXTENSIONS = {".pdf"}


def expand_glob_patterns(patterns):
    """Expand glob patterns in a list of file paths."""
    expanded_files = []
    for pattern in patterns:
        # Check if the pattern contains glob characters
        if any(c in pattern for c in "*?[]"):
            # Use glob to expand the pattern
            matches = glob.glob(pattern, recursive=True)
            if matches:
                expanded_files.extend(matches)
            else:
                # If no matches, keep the original pattern
                expanded_files.append(pattern)
        else:
            # Not a glob pattern, keep as is
            expanded_files.append(pattern)
    return expanded_files


def _execute_fzf(input_data, multi=False):
    """
    Runs fzf as a subprocess, feeding it input_data.
    Returns the selected items.
    """
    if not shutil.which("fzf"):
        return []  # fzf not available

    fzf_command = ["fzf", "--read0"]
    if multi:
        fzf_command.append("--multi")

    # Recommended flags for a good experience
    fzf_command.extend(["--height", "80%", "--reverse"])

    process = subprocess.Popen(
        fzf_command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=False,  # Use binary mode for null character handling
    )
    # fzf expects a null-separated list of strings for multi-line items
    # Join with null character instead of newline
    input_bytes = "\0".join(input_data).encode("utf-8")
    stdout, _ = process.communicate(input_bytes)

    if process.returncode == 0:
        # fzf returns selected items null-separated when using --read0
        output = stdout.decode("utf-8").rstrip("\0\n")
        return output.split("\0") if output else []
    else:
        # User cancelled (e.g., pressed Esc)
        return []


def run_fzf(input_data, multi=False, coder=None):
    """
    Runs fzf as a subprocess, feeding it input_data.
    Returns the selected items.
    """
    if not shutil.which("fzf"):
        return []  # fzf not available

    tui = None
    if coder is not None and coder.tui:
        tui = coder.tui()

    result = []

    if tui:
        result = tui.run_obstructive(_execute_fzf, input_data, multi=multi)

    else:
        result = _execute_fzf(input_data, multi=multi)

    return result


class IgnorantTemporaryDirectory:
    def __init__(self):
        if sys.version_info >= (3, 10):
            self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        else:
            self.temp_dir = tempfile.TemporaryDirectory()

    def __enter__(self):
        return self.temp_dir.__enter__()

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.cleanup()

    def cleanup(self):
        try:
            self.temp_dir.cleanup()
        except (OSError, PermissionError, RecursionError):
            pass  # Ignore errors (Windows and potential recursion)

    def __getattr__(self, item):
        return getattr(self.temp_dir, item)


class ChdirTemporaryDirectory(IgnorantTemporaryDirectory):
    def __init__(self):
        try:
            self.cwd = os.getcwd()
        except FileNotFoundError:
            self.cwd = None

        super().__init__()

    def __enter__(self):
        res = super().__enter__()
        os.chdir(Path(self.temp_dir.name).resolve())
        return str(Path(res).resolve())

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.cwd:
            try:
                os.chdir(self.cwd)
            except FileNotFoundError:
                pass
        super().__exit__(exc_type, exc_val, exc_tb)


class GitTemporaryDirectory(ChdirTemporaryDirectory):
    def __enter__(self):
        dname = super().__enter__()
        self.repo = make_repo(dname)
        return dname

    def __exit__(self, exc_type, exc_val, exc_tb):
        del self.repo
        super().__exit__(exc_type, exc_val, exc_tb)


def make_repo(path=None):
    import git

    if not path:
        path = "."
    repo = git.Repo.init(path)
    repo.config_writer().set_value("user", "name", "Test User").release()
    repo.config_writer().set_value("user", "email", "testuser@example.com").release()

    return repo


def is_image_file(file_name):
    """
    Check if the given file name has an image file extension.

    :param file_name: The name of the file to check.
    :return: True if the file is an image, False otherwise.
    """
    file_name = str(file_name)  # Convert file_name to string
    return any(file_name.endswith(ext) for ext in IMAGE_EXTENSIONS)


def classify_media_file(file_name):
    """Return the canonical media kind for a path, or None for text files.

    ``.pdf`` stays in :data:`IMAGE_EXTENSIONS` for legacy ``is_image_file``
    callers, but is classified as a ``file`` input here.
    """
    extension = os.path.splitext(str(file_name).lower())[1]

    if extension in DOCUMENT_EXTENSIONS:
        return "file"

    if extension in IMAGE_EXTENSIONS:
        return "image"

    if extension in AUDIO_EXTENSIONS:
        return "audio"

    if extension in VIDEO_EXTENSIONS:
        return "video"

    return None


def is_audio_file(file_name):
    """Check whether a path has a supported audio extension."""
    return classify_media_file(file_name) == "audio"


def is_video_file(file_name):
    """Check whether a path has a supported video extension."""
    return classify_media_file(file_name) == "video"


def is_document_file(file_name):
    """Check whether a path is a document input (currently PDF)."""
    return classify_media_file(file_name) == "file"


def is_media_file(file_name):
    """Check whether a path is any non-text media input."""
    return classify_media_file(file_name) is not None


def safe_abs_path(res):
    "Gives an abs path, which safely returns a full (not 8.3) windows path"
    res = Path(res).resolve()
    return str(res)


def safe_relpath(path, start=None):
    """Return ``os.path.relpath(path, start)``, falling back to *path* on cross-drive.

    On Windows, ``os.path.relpath`` raises ``ValueError`` when *path* and *start*
    (or the implicit CWD) are on different drives. Keep the absolute path in that
    case instead of crashing.
    """
    try:
        return os.path.relpath(path, start)
    except ValueError:
        return str(path)


def format_content(role, content):
    formatted_lines = []
    for line in content.splitlines():
        formatted_lines.append(f"{role} {line}")
    return "\n".join(formatted_lines)


def format_messages(messages, title=None):
    output = []
    if title:
        output.append(f"{title.upper()} {'*' * 50}")

    for msg in messages:
        output.append("-------")
        role = msg["role"].upper()
        content = msg.get("content")
        if isinstance(content, list):  # Handle list content (e.g., image messages)
            for item in content:
                if isinstance(item, dict):
                    for key, value in item.items():
                        if isinstance(value, dict) and "url" in value:
                            output.append(f"{role} {key.capitalize()} URL: {value['url']}")
                        else:
                            output.append(f"{role} {key}: {value}")
                else:
                    output.append(f"{role} {item}")
        elif isinstance(content, str):  # Handle string content
            # For large content, especially with many files, use a truncated display approach
            if len(content) > 5000:
                # Count the number of code blocks (approximation)
                fence_count = content.count("```") // 2
                if fence_count > 5:
                    # Show truncated content with file count for large files to improve performance
                    first_line = content.split("\n", 1)[0]
                    output.append(
                        f"{role} {first_line} [content with ~{fence_count} files truncated]"
                    )
                else:
                    output.append(format_content(role, content))
            else:
                output.append(format_content(role, content))
        function_call = msg.get("function_call")
        if function_call:
            output.append(f"{role} Function Call: {function_call}")

    return "\n".join(output)


def show_messages(messages, title=None, functions=None):
    formatted_output = format_messages(messages, title)
    print(formatted_output)

    if functions:
        dump(functions)


def split_chat_history_markdown(text, include_tool=False):
    messages = []
    user = []
    assistant = []
    tool = []
    lines = text.splitlines(keepends=True)

    def append_msg(role, lines):
        lines = "".join(lines)
        if lines.strip():
            messages.append(dict(role=role, content=lines))

    for line in lines:
        if line.startswith("# "):
            continue
        if line.startswith("> "):
            append_msg("assistant", assistant)
            assistant = []
            append_msg("user", user)
            user = []
            tool.append(line[2:])
            continue
        # if line.startswith("#### /"):
        #    continue

        if line.startswith("#### "):
            append_msg("assistant", assistant)
            assistant = []
            append_msg("tool", tool)
            tool = []

            content = line[5:]
            user.append(content)
            continue

        append_msg("user", user)
        user = []
        append_msg("tool", tool)
        tool = []

        assistant.append(line)

    append_msg("assistant", assistant)
    append_msg("user", user)

    if not include_tool:
        messages = [m for m in messages if m["role"] != "tool"]

    return messages


def get_pip_install(args):
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--upgrade",
        "--upgrade-strategy",
        "only-if-needed",
    ]
    cmd += args
    return cmd


def get_self_upgrade_command():
    """Return the command used to upgrade cecli for the current install method."""
    # pipx sets these environment variables inside each tool's venv
    if os.environ.get("PIPX_VENV_DIR") or os.environ.get("PIPX_PACKAGE_DIR"):
        return ["pipx", "upgrade", "cecli-dev"]

    if _is_uv_tool_env():
        return ["uv", "tool", "upgrade", "--native-tls", "cecli-dev"]

    return get_pip_install(["cecli-dev"])


def _is_pip_install_command(cmd):
    """Return True if cmd is a `python -m pip install ...` invocation."""
    try:
        i = cmd.index("-m")
    except ValueError:
        return False
    return i + 2 < len(cmd) and cmd[i + 1] == "pip" and cmd[i + 2] == "install"


def _is_uv_tool_env():
    """Return True if running inside a `uv tool install` environment."""
    cfg = Path(sys.prefix) / "pyvenv.cfg"
    try:
        if not (cfg.exists() and "uv = " in cfg.read_text(errors="replace")):
            return False
    except OSError:
        return False

    prefix = Path(sys.prefix)
    tool_dir = os.environ.get("UV_TOOL_DIR")
    if tool_dir:
        try:
            if prefix.is_relative_to(tool_dir):
                return True
        except (ValueError, OSError):
            pass

    # Default uv tool installs live under ".../uv/tools/<name>".
    # A plain `uv venv` project venv does not have the uv/tools path parts.
    return "uv" in prefix.parts and "tools" in prefix.parts


def run_install(cmd):
    print()
    print("Installing:", printable_shell_command(cmd))

    if _is_pip_install_command(cmd):
        # First ensure pip is available
        ensurepip_cmd = [sys.executable, "-m", "ensurepip", "--upgrade"]
        try:
            subprocess.run(ensurepip_cmd, capture_output=True, check=False)
        except Exception:
            pass  # Continue even if ensurepip fails

    try:
        from cecli.waiting import Spinner

        output = []
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            universal_newlines=True,
            encoding=getattr(sys.stdout, "encoding", None) or "utf-8",
            errors="replace",
        )
        spinner = Spinner("Installing...")

        while True:
            char = process.stdout.read(1)
            if not char:
                break

            output.append(char)
            spinner.step()

        spinner.end()
        return_code = process.wait()
        output = "".join(output)

        if return_code == 0:
            print("Installation complete.")
            print()
            return True, output

    except subprocess.CalledProcessError as e:
        print(f"\nError running pip install: {e}")

    print("\nInstallation failed.\n")

    return False, output


def find_common_root(abs_fnames):
    try:
        if len(abs_fnames) == 1:
            return safe_abs_path(os.path.dirname(list(abs_fnames)[0]))
        elif abs_fnames:
            return safe_abs_path(os.path.commonpath(list(abs_fnames)))
    except (OSError, ValueError):
        # ValueError: cross-drive commonpath on Windows (e.g. C: vs E:).
        pass
    # Restore the original safe fallback: callers assign this straight to
    # Coder.root, and Path(False) (or the implicit None for empty input)
    # would TypeError on the next Path(root) call. "" resolves as the CWD,
    # matching the pre-existing behavior.
    return ""


def format_tokens(count):
    if count < 1000:
        return f"{count}"
    elif count < 10000:
        return f"{count / 1000:.1f}k"
    else:
        return f"{round(count / 1000)}k"


def touch_file(fname):
    fname = Path(fname)
    try:
        fname.parent.mkdir(parents=True, exist_ok=True)
        fname.touch()
        return True
    except OSError:
        return False


async def check_pip_install_extra(
    io, module, prompt, pip_install_cmd=None, self_update=False, cmd=None
):
    if module:
        for _attempt in range(2):
            try:
                __import__(module)
                return True
            except ssl.SSLError:
                # OpenSSL CONF module lazy-init flake (WSL2 + OpenSSL 3.5 + Py3.14):
                # the very first SSL context creation can fail with
                # ``[CONF: MODULE_INITIALIZATION_ERROR]`` / "unknown error (0x0)",
                # and a second attempt succeeds. Mirrors llms.runtime.make_client.
                if _attempt == 0:
                    continue
                raise
            except (ImportError, ModuleNotFoundError, RuntimeError):
                break

    if cmd is None:
        cmd = get_pip_install(pip_install_cmd or [])

    if prompt:
        io.tool_warning(prompt)

    if self_update and platform.system() == "Windows":
        io.tool_output("Run this command to update:")
        print()
        print(printable_shell_command(cmd))  # plain print so it doesn't line-wrap
        return

    run_prompt = "Run pip install?"
    if cmd and cmd[0] == "uv":
        run_prompt = "Run uv tool upgrade?"
    elif cmd and cmd[0] == "pipx":
        run_prompt = "Run pipx upgrade?"

    if not await io.confirm_ask(run_prompt, default="y", subject=printable_shell_command(cmd)):
        return

    success, output = run_install(cmd)
    if success:
        if not module:
            return True
        try:
            __import__(module)
            return True
        except (ImportError, ModuleNotFoundError, RuntimeError) as err:
            io.tool_error(str(err))
            pass

    io.tool_error(output)

    print()
    print("Install failed, try running this command manually:")
    print(printable_shell_command(cmd))


def printable_shell_command(cmd_list):
    """
    Convert a list of command arguments to a properly shell-escaped string.

    Args:
        cmd_list (list): List of command arguments.

    Returns:
        str: Shell-escaped command string.
    """
    return shlex.join(cmd_list)


def split_concatenated_json(s: str) -> list[str]:
    """
    Splits a string containing one or more concatenated JSON objects
    and returns them as a list of raw strings.
    """
    res = []
    decoder = json.JSONDecoder()
    idx = 0
    s_len = len(s)

    while idx < s_len:
        # 1. Use Regex-free "find" to jump to the next potential JSON start
        # This replaces your manual 'while s[i].isspace()' loop
        brace_idx = s.find("{", idx)
        bracket_idx = s.find("[", idx)

        # Determine the earliest starting point
        if brace_idx == -1 and bracket_idx == -1:
            # No more JSON documents found, but check for trailing text
            remainder = s[idx:].strip()
            if remainder:
                res.append(s[idx:])
            break

        # Set idx to the first '{' or '[' found
        start_index = (
            min(brace_idx, bracket_idx)
            if (brace_idx != -1 and bracket_idx != -1)
            else max(brace_idx, bracket_idx)
        )

        try:
            # 2. Let the C-optimized parser find the end of the object
            _, end_idx = decoder.raw_decode(s, start_index)

            # 3. Slice the original string and add to results
            res.append(s[start_index:end_idx])

            # Move our pointer to the end of the last document
            idx = end_idx

        except json.JSONDecodeError:
            # If it looks like JSON but fails (e.g. malformed),
            # we skip this character and try to find the next valid start
            idx = start_index + 1

    return res


def parse_concatenated_json(s: str) -> list:
    objs = []
    decoder = json.JSONDecoder()
    idx = 0
    s_len = len(s)

    while idx < s_len:
        # Jump to the next potential start of a JSON object or array
        # This skips whitespace, commas, or "noise" between documents instantly
        brace_idx = s.find("{", idx)
        bracket_idx = s.find("[", idx)

        # Determine which one comes first
        if brace_idx == -1 and bracket_idx == -1:
            break
        elif brace_idx == -1:
            idx = bracket_idx
        elif bracket_idx == -1:
            idx = brace_idx
        else:
            idx = min(brace_idx, bracket_idx)

        try:
            # raw_decode attempts to parse starting exactly at idx
            obj, end_idx = decoder.raw_decode(s, idx)
            objs.append(obj)
            idx = end_idx
        except json.JSONDecodeError:
            # If it's a false start (like a { inside a non-JSON string),
            # skip it and keep looking
            idx += 1

    return objs


class IncrementalJsonExtractor:
    """Incrementally extract complete JSON objects from streamed text using raw_decode."""

    def __init__(self, normalizer=None) -> None:
        self._decoder = json.JSONDecoder()
        self._normalizer = normalizer
        self._buffer = ""
        self.raw_text = ""
        self.last_object_end = 0

    @property
    def committed_text(self) -> str:
        """Return raw text up through the end of the last emitted JSON object."""

        if self.last_object_end <= 0:
            return ""

        return self.raw_text[: self.last_object_end].strip()

    def reset(self) -> None:
        """Clear accumulated raw text and partial JSON buffer."""

        self._buffer = ""
        self.raw_text = ""
        self.last_object_end = 0

    def feed(self, chunk: str) -> list:
        """Consume a text chunk and return any newly completed JSON objects."""

        if not chunk:
            return []

        self.raw_text += chunk
        self._buffer += chunk

        return self._drain(allow_unclosed_array=True)

    def flush(self) -> list:
        """Drop any unclosed leading ``[`` and recover complete inner objects."""

        if not self._buffer:
            return []

        return self._drain(allow_unclosed_array=False)

    def _drain(self, *, allow_unclosed_array: bool) -> list:
        emitted = []

        while True:
            obj_start = self._buffer.find("{")
            arr_start = self._buffer.find("[")

            if arr_start >= 0 and (obj_start < 0 or arr_start < obj_start):
                if arr_start > 0:
                    self._buffer = self._buffer[arr_start:]

                after_bracket = self._buffer[1:].lstrip()

                if not after_bracket:
                    if allow_unclosed_array:
                        break

                    self._buffer = ""
                    break

                if not after_bracket.startswith("{"):
                    self._buffer = self._buffer[1:]
                    continue

                end = _find_balanced_json_end(self._buffer, "[", "]")

                if end < 0:
                    if allow_unclosed_array:
                        break

                    self._buffer = self._buffer[1:]
                    continue

                candidate = self._buffer[: end + 1]
                rest = self._buffer[end + 1 :]

                try:
                    parsed, _decoded_end = self._decoder.raw_decode(candidate, 0)
                except json.JSONDecodeError:
                    self._buffer = candidate[1:] + rest
                    continue

                if not isinstance(parsed, list) or not parsed:
                    self._buffer = candidate[1:] + rest
                    continue

                if self._normalizer is not None:
                    raw_target = parsed[0] if len(parsed) == 1 else {"actions": parsed}
                    normalized = self._normalizer(raw_target)

                    if normalized is None:
                        self._buffer = candidate[1:] + rest
                        continue

                    parsed = normalized

                self._buffer = rest
                self.last_object_end = len(self.raw_text) - len(self._buffer)
                emitted.append(parsed)
                continue

            if obj_start < 0:
                self._buffer = ""
                break

            if obj_start > 0:
                self._buffer = self._buffer[obj_start:]

            end = _find_json_object_end(self._buffer)

            if end < 0:
                break

            candidate = self._buffer[: end + 1]
            self._buffer = self._buffer[end + 1 :]

            try:
                parsed, _decoded_end = self._decoder.raw_decode(candidate, 0)
            except json.JSONDecodeError:
                # Discard only the opening brace so a later valid object survives.
                self._buffer = candidate[1:] + self._buffer
                continue

            if self._normalizer is not None:
                parsed = self._normalizer(parsed)

                if parsed is None:
                    continue

            self.last_object_end = len(self.raw_text) - len(self._buffer)
            emitted.append(parsed)

        return emitted

    def peek_partial_type_text(self) -> Optional[tuple[str, bool]]:
        """Extract decoded partial ``type_text`` text from the unclosed buffer, if present."""

        return extract_partial_type_text(self._buffer)

    def peek_closed_target(self) -> Optional[str]:
        """Return a closed ``target`` string for an in-flight grounded action."""

        return extract_closed_target_description(self._buffer)


_SIMPLE_JSON_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}
_TYPE_TEXT_ACTION_RE = re.compile(r'"type"\s*:\s*"(?:type_text|type)"')
_TYPE_TEXT_FIELD_RE = re.compile(r'"(?:text|value)"\s*:\s*"')
_GROUNDED_ACTION_RE = re.compile(
    r'"type"\s*:\s*"(?:move|hover|click|drag|scroll|(?:left|right|middle|double|triple)(?:[\s_-]*click)?)"'
)
_TARGET_FIELD_RE = re.compile(r'"target"\s*:\s*"')
_SHORTHAND_GROUNDED_RE = re.compile(r'"(?:move|hover|click|double|triple|right|middle)"\s*:\s*"')


def extract_partial_type_text(buffer: str) -> Optional[tuple[str, bool]]:
    """Decode an in-flight JSON ``type_text`` string prefix from ``buffer``.

    Returns ``(decoded_text, is_complete)`` once the ``text``/``value`` string
    has opened, pausing cleanly before any incomplete escape sequence (such as
    a trailing backslash or truncated ``\\uXXXX``). Returns ``None`` if the
    buffer does not contain an active ``type_text`` action object.
    """

    if not buffer:
        return None

    obj_start = buffer.find("{")

    if obj_start < 0:
        return None

    snippet = buffer[obj_start:]

    if not _TYPE_TEXT_ACTION_RE.search(snippet):
        return None

    match = _TYPE_TEXT_FIELD_RE.search(snippet)

    if match is None:
        return None

    raw = snippet[match.end() :]
    out: list[str] = []
    idx = 0
    length = len(raw)

    while idx < length:
        ch = raw[idx]

        if ch == '"':
            return "".join(out), True

        if ch == "\\":
            if idx + 1 >= length:
                break

            esc = raw[idx + 1]

            if esc in _SIMPLE_JSON_ESCAPES:
                out.append(_SIMPLE_JSON_ESCAPES[esc])
                idx += 2
                continue

            if esc == "u":
                if idx + 6 > length:
                    break

                hex_digits = raw[idx + 2 : idx + 6]

                try:
                    codepoint = int(hex_digits, 16)
                except ValueError:
                    break

                out.append(chr(codepoint))
                idx += 6
                continue

            break

        out.append(ch)
        idx += 1

    return "".join(out), False


def _find_json_object_end(text: str) -> int:
    """Return index of the matching closing brace for ``text[0] == '{'``, or -1."""

    return _find_balanced_json_end(text, "{", "}")


def _find_balanced_json_end(text: str, open_ch: str, close_ch: str) -> int:
    """Return index of the matching ``close_ch`` for ``text[0] == open_ch``, or -1."""

    depth = 0
    in_string = False
    escape = False

    for index, ch in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False

            continue

        if ch == '"':
            in_string = True
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1

            if depth == 0:
                return index

    return -1


def copy_tool_call(tool_call):
    """
    Copies a tool call whether it's a Pydantic model, SimpleNamespace, or dict.
    """
    from types import SimpleNamespace

    if hasattr(tool_call, "model_copy"):
        return tool_call.model_copy(deep=True)
    if isinstance(tool_call, SimpleNamespace):
        import copy

        return copy.deepcopy(tool_call)
    if isinstance(tool_call, dict):
        import copy

        return copy.deepcopy(tool_call)
    return tool_call


def tool_call_to_dict(tool_call):
    """
    Converts any tool-call representation to a dict.
    """
    if hasattr(tool_call, "model_dump"):
        return tool_call.model_dump()
    if hasattr(tool_call, "__dict__"):
        res = dict(tool_call.__dict__)
        if "function" in res and hasattr(res["function"], "__dict__"):
            res["function"] = dict(res["function"].__dict__)
        return res
    if isinstance(tool_call, dict):
        return tool_call
    return {}


def extract_closed_target_description(buffer: str) -> Optional[str]:
    """Return a decoded, closed ``target`` value for an in-flight grounded action."""

    if not buffer:
        return None

    search_scope = buffer
    actions_match = re.search(r'"actions"\s*:\s*\[', buffer)
    array_start = None

    if actions_match:
        array_start = actions_match.end()
    else:
        stripped_idx = len(buffer) - len(buffer.lstrip())
        arr_pos = buffer.find("[", stripped_idx)
        obj_pos = buffer.find("{", stripped_idx)

        if arr_pos >= 0 and (obj_pos < 0 or arr_pos < obj_pos):
            array_start = arr_pos + 1

    if array_start is not None:
        after_bracket = buffer[array_start:]
        first_obj = after_bracket.find("{")

        if first_obj < 0:
            return None

        candidate = after_bracket[first_obj:]
        brace_depth = 0
        in_str = False
        escaped = False
        first_end = None

        for idx, ch in enumerate(candidate):
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                brace_depth += 1
            elif ch == "}":
                brace_depth -= 1

                if brace_depth == 0:
                    first_end = idx + 1
                    break

        search_scope = candidate[:first_end] if first_end is not None else candidate

    action_match = _GROUNDED_ACTION_RE.search(search_scope)

    if action_match:
        field_match = _TARGET_FIELD_RE.search(search_scope, pos=action_match.end())

        if not field_match:
            return None

        decoded, is_complete = _decode_json_string_prefix(search_scope[field_match.end() :])
    else:
        shorthand_match = _SHORTHAND_GROUNDED_RE.search(search_scope)

        if not shorthand_match:
            return None

        decoded, is_complete = _decode_json_string_prefix(search_scope[shorthand_match.end() :])

    if not is_complete:
        return None

    cleaned = decoded.strip()
    return cleaned or None


def _decode_json_string_prefix(raw: str) -> tuple[str, bool]:
    out: list[str] = []
    idx = 0
    length = len(raw)

    while idx < length:
        ch = raw[idx]

        if ch == '"':
            return "".join(out), True

        if ch == "\\":
            if idx + 1 >= length:
                break

            esc = raw[idx + 1]

            if esc in _SIMPLE_JSON_ESCAPES:
                out.append(_SIMPLE_JSON_ESCAPES[esc])
                idx += 2
                continue

            if esc == "u":
                if idx + 6 > length:
                    break

                hex_digits = raw[idx + 2 : idx + 6]

                try:
                    codepoint = int(hex_digits, 16)
                except ValueError:
                    break

                out.append(chr(codepoint))
                idx += 6
                continue

            out.append(esc)
            idx += 2
            continue

        out.append(ch)
        idx += 1

    return "".join(out), False
