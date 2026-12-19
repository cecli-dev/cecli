import os
import re
from pathlib import Path
from typing import List

from cecli.commands.utils.base_command import BaseCommand
from cecli.commands.utils.helpers import (
    format_command_result,
    get_file_completions,
    parse_quoted_filenames,
    quote_filename,
)
from cecli.helpers.llms.media import media_unsupported_message
from cecli.helpers.read_only_policy import is_coder_read_only_path
from cecli.utils import classify_media_file, run_fzf, safe_relpath


class AddCommand(BaseCommand):
    NORM_NAME = "add"
    DESCRIPTION = "Add files to the chat so cecli can edit them or review them in detail"
    show_completion_notification = False

    @classmethod
    async def execute(cls, io, coder, args, **kwargs):
        """Execute the add command with given parameters."""
        if not args.strip():
            all_files = coder.get_all_relative_files()
            files_in_chat = coder.get_inchat_relative_files()
            addable_files = sorted(set(all_files) - set(files_in_chat))
            if not addable_files:
                io.tool_output("No files available to add.")
                return format_command_result(io, "add", "No files available to add")
            selected_files = run_fzf(addable_files, multi=True, coder=coder)
            if not selected_files:
                return format_command_result(io, "add", "No files selected")
            args = " ".join([quote_filename(f) for f in selected_files])

        all_matched_files = set()

        filenames = parse_quoted_filenames(args)
        for word in filenames:
            if Path(word).is_absolute():
                fname = Path(word)
            else:
                fname = Path(coder.root) / word

            if coder.repo and coder.repo.ignored_file(fname) and not coder.add_gitignore_files:
                io.tool_warning(f"Skipping {fname} due to cecli.ignore or --subtree-only.")
                continue

            if fname.exists():
                if fname.is_file():
                    all_matched_files.add(str(fname))
                    continue
                # an existing dir, escape any special chars so they won't be globs
                word = re.sub(r"([\*\?\[\]])", r"[\1]", word)

            matched_files = cls.glob_filtered_to_repo(coder, word)
            if matched_files:
                all_matched_files.update(matched_files)
                continue

            if "*" in str(fname) or "?" in str(fname):
                io.tool_error(f"No match, and cannot create file with wildcard characters: {fname}")
                continue

            if fname.exists() and fname.is_dir() and coder.repo:
                io.tool_error(f"Directory {fname} is not in git.")
                io.tool_output(f"You can add to git with: /git add {fname}")
                continue

            confirm_fname = safe_relpath(fname)
            if len(confirm_fname) > 64:
                confirm_fname = f".../{os.path.basename(confirm_fname)}"

            # Check if the path matches any exempt-path regex patterns
            exempt_paths = getattr(coder.args, "exempt_paths", None) or []
            if exempt_paths:
                try:
                    rel_norm = os.path.relpath(fname, coder.root).replace("\\", "/")
                except ValueError:
                    rel_norm = str(fname).replace("\\", "/")
                if any(re.search(p, rel_norm) for p in exempt_paths):
                    io.tool_error(
                        f"Path '{confirm_fname}' matches an exempt-path pattern. "
                        "Skipping file creation."
                    )
                    continue

            if is_coder_read_only_path(coder, fname):
                io.tool_error(
                    f"Path '{confirm_fname}' matches read-only-paths (never-edit) policy. "
                    "Skipping file creation."
                )
                continue

            if await io.confirm_ask(
                f"No files matched '{confirm_fname}'. Do you want to create this file?"
            ):
                try:
                    fname.parent.mkdir(parents=True, exist_ok=True)
                    fname.touch()
                    all_matched_files.add(str(fname))
                except OSError as e:
                    io.tool_error(f"Error creating file {fname}: {e}")

        for matched_file in sorted(all_matched_files):
            abs_file_path = coder.abs_root_path(matched_file)

            blocked = cls._add_blocked_message(coder, matched_file)
            if blocked:
                io.tool_error(blocked)
                continue

            if is_coder_read_only_path(coder, matched_file) or is_coder_read_only_path(
                coder, abs_file_path
            ):
                if abs_file_path in coder.abs_read_only_fnames:
                    io.tool_warning(
                        f"{matched_file} is protected by read-only-paths and remains read-only."
                    )
                else:
                    coder.abs_fnames.discard(abs_file_path)
                    coder.abs_read_only_stubs_fnames.discard(abs_file_path)
                    coder.abs_read_only_fnames.add(abs_file_path)
                    rel_fname = coder.get_rel_fname(abs_file_path)
                    io.tool_output(
                        f"Added {rel_fname} to the chat (read-only; protected by read-only-paths)"
                    )
                continue

            if abs_file_path in coder.abs_fnames:
                io.tool_error(f"{matched_file} is already in the chat as an editable file")
                continue
            elif abs_file_path in coder.abs_read_only_stubs_fnames:
                if coder.repo and coder.repo.path_in_repo(matched_file):
                    coder.abs_read_only_stubs_fnames.remove(abs_file_path)
                    coder.abs_fnames.add(abs_file_path)
                    io.tool_output(
                        f"Moved {matched_file} from read-only (stub) to editable files in the chat"
                    )
                else:
                    io.tool_error(f"Cannot add {matched_file} as it's not part of the repository")
            elif abs_file_path in coder.abs_read_only_fnames:
                if coder.repo and coder.repo.path_in_repo(matched_file):
                    coder.abs_read_only_fnames.remove(abs_file_path)
                    coder.abs_fnames.add(abs_file_path)
                    io.tool_output(
                        f"Moved {matched_file} from read-only to editable files in the chat"
                    )
                else:
                    io.tool_error(f"Cannot add {matched_file} as it's not part of the repository")
            else:
                active_model = coder.get_active_model()
                unsupported = media_unsupported_message(
                    active_model.info, matched_file, active_model.name
                )
                if unsupported:
                    io.tool_error(unsupported)
                    continue
                if classify_media_file(matched_file):
                    coder.abs_fnames.add(abs_file_path)
                    fname = coder.get_rel_fname(abs_file_path)
                    io.tool_output(f"Added {fname} to the chat")
                    coder.check_added_files()
                    continue
                try:
                    content = io.read_text(abs_file_path)
                except (ValueError, UnicodeError, UnicodeDecodeError, OSError) as exc:
                    # Binary or undecodable files (e.g. .git/objects/pack/*.rev)
                    # raise ValueError("Could not determine text encoding ...")
                    # from decoding.safe_open. Skip them gracefully instead of
                    # crashing the session.
                    msg = str(exc)
                    if "Could not determine text encoding" in msg or isinstance(
                        exc, (UnicodeError, UnicodeDecodeError)
                    ):
                        io.tool_warning(
                            f"Skipping {matched_file}: not decodable as text "
                            "(binary or unknown encoding)"
                        )
                    else:
                        io.tool_error(f"Skipping {matched_file}: {exc}")
                    continue
                if content is None:
                    io.tool_error(f"Unable to read {matched_file}")
                else:
                    coder.abs_fnames.add(abs_file_path)
                    fname = coder.get_rel_fname(abs_file_path)
                    io.tool_output(f"Added {fname} to the chat")
                    coder.check_added_files()

                    # Recalculate context block tokens if using agent mode
                    if hasattr(coder, "_calculate_context_block_tokens"):
                        coder._calculate_context_block_tokens()

        if coder.repo_map:
            map_tokens = coder.repo_map.max_map_tokens
            map_mul_no_files = coder.repo_map.map_mul_no_files
        else:
            map_tokens = 0
            map_mul_no_files = 1

        from cecli.commands import SwitchCoderSignal

        raise SwitchCoderSignal(
            edit_format=coder.edit_format,
            summarize_from_coder=False,
            from_coder=coder,
            map_tokens=map_tokens,
            map_mul_no_files=map_mul_no_files,
            show_announcements=False,
        )

    @classmethod
    def glob_filtered_to_repo(cls, coder, pattern: str) -> List[str]:
        """Glob pattern and filter results to repository files."""
        if not pattern.strip():
            return []
        try:
            if os.path.isabs(pattern):
                # Handle absolute paths
                raw_matched_files = [Path(pattern)]
            else:
                try:
                    raw_matched_files = list(Path(coder.root).glob(pattern))
                except (IndexError, AttributeError):
                    raw_matched_files = []
        except ValueError:
            # This error will be handled by the caller
            raw_matched_files = []

        matched_files = []
        for fn in raw_matched_files:
            matched_files += cls.expand_subdir(fn)

        matched_files = [
            fn.relative_to(coder.root) for fn in matched_files if fn.is_relative_to(coder.root)
        ]

        # if repo, filter against it
        if coder.repo:
            git_files = coder.repo.get_tracked_files()
            matched_files = [fn for fn in matched_files if str(fn) in git_files]

        return list(map(str, matched_files))

    @staticmethod
    def expand_subdir(file_path: Path) -> List[Path]:
        """Expand a directory path to all files within it."""
        if file_path.is_file():
            return [file_path]

        if file_path.is_dir():
            files = []
            for file in file_path.rglob("*"):
                if file.is_file():
                    files.append(file)
            return files

        return []

    @classmethod
    def get_completions(cls, io, coder, args) -> List[str]:
        """Get completion options for add command."""
        # Get both directory-based completions and filtered "all" completions
        directory_completions = get_file_completions(
            coder,
            args=args,
            completion_type="directory",
            include_directories=True,
            filter_in_chat=False,
        )

        all_completions = get_file_completions(
            coder, args=args, completion_type="all", include_directories=False, filter_in_chat=True
        )

        # Return the joint set (union) of both completion types
        joint_set = set(directory_completions) | set(all_completions)
        return sorted(joint_set)

    @classmethod
    def get_help(cls) -> str:
        """Get help text for the add command."""
        help_text = super().get_help()
        help_text += "\nUsage:\n"
        help_text += "  /add              # Interactive file selection using fuzzy finder\n"
        help_text += "  /add <files>      # Add specific files or glob patterns\n"
        help_text += "\nExamples:\n"
        help_text += "  /add              # Use fuzzy finder to select files\n"
        help_text += "  /add *.py         # Add all Python files\n"
        help_text += "  /add main.py      # Add main.py\n"
        help_text += '  /add "file with spaces.py"  # Add file with spaces\n'
        help_text += (
            "\nThis command adds files to the chat so cecli can edit them or review them in"
            " detail.\n"
        )
        help_text += "If a file doesn't exist, you'll be asked if you want to create it.\n"
        help_text += "Files can be moved from read-only to editable status.\n"
        help_text += "Image files can be added if the model supports vision.\n"
        return help_text

    @staticmethod
    def _display_add_path(matched_file: str) -> str:
        try:
            label = os.path.relpath(matched_file)
        except ValueError:
            label = matched_file
        if len(label) > 64:
            label = f".../{os.path.basename(label)}"
        return label

    @staticmethod
    def _git_repo_for_add_check(coder, matched_file: str):
        """Resolve the GitRepo used for ignore checks (RepoSet-aware)."""
        repo = coder.repo
        if not repo:
            return None, matched_file
        if hasattr(repo, "repo_for_rel_path"):
            git_repo = repo.repo_for_rel_path(matched_file)
            try:
                rel = repo.path_relative_to_repo(matched_file, git_repo)
            except (ValueError, OSError):
                rel = matched_file
            return git_repo, rel
        return repo, matched_file

    @classmethod
    def _add_blocked_message(cls, coder, matched_file: str) -> str | None:
        """
        Explain why /add refused a path. Distinguishes .gitignore vs .cecli.ignore when possible.
        """
        if not coder.repo or coder.add_gitignore_files:
            return None
        if not coder.repo.git_ignored_file(matched_file):
            return None

        display = cls._display_add_path(matched_file)
        git_repo, rel = cls._git_repo_for_add_check(coder, matched_file)
        if not git_repo:
            return (
                f"Can't add {display}: excluded by ignore rules for this session. "
                "Confirm Settings \u2192 project folder is the git root for this file."
            )

        gitignore_hit = False
        cecli_hit = False
        if hasattr(git_repo, "_is_gitignored_by_pathspec"):
            try:
                gitignore_hit = bool(git_repo._is_gitignored_by_pathspec(rel))
            except (ValueError, OSError):
                gitignore_hit = False

        ignore_file = getattr(git_repo, "cecli_ignore_file", None) or getattr(
            git_repo, "aider_ignore_file", None
        )
        if ignore_file and Path(ignore_file).is_file() and hasattr(git_repo, "ignored_file_raw"):
            try:
                cecli_hit = bool(git_repo.ignored_file_raw(rel))
            except (ValueError, OSError):
                cecli_hit = False

        if cecli_hit and not gitignore_hit:
            return (
                f"Can't add {display}: blocked by {Path(ignore_file).name} "
                "(cecli ignore rules), not .gitignore."
            )
        if gitignore_hit:
            return (
                f"Can't add {display}: matched .gitignore under the session workspace. "
                "If this is normal tracked source, check the project folder in Settings."
            )
        return (
            f"Can't add {display}: excluded by ignore rules for this session "
            "(.gitignore and/or cecli ignore). "
            "Confirm the project folder is the git root that contains this file."
        )
