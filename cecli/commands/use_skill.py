"""``/use-skill`` — single-invocation skill execution without tool calls."""

from typing import List

from cecli.commands.utils.base_command import BaseCommand
from cecli.helpers.skills import SkillsManager

_FLAGS = ("--dry-run", "--apply", "--list")


class UseSkillCommand(BaseCommand):
    NORM_NAME = "use-skill"
    DESCRIPTION = "Invoke a skill once without adding it to standing context"
    show_completion_notification = True

    @classmethod
    def _manager(cls, coder):
        """Return the coder's SkillsManager, or a transient one if unset."""
        manager = getattr(coder, "skills_manager", None)
        if manager is not None:
            return manager

        root = getattr(coder, "root", None) or getattr(coder, "primary_root", None)
        return SkillsManager(directory_paths=[], root=root, coder=coder)

    @classmethod
    def _print_available_skills(cls, io, coder):
        """Print a readable list of discoverable skills."""
        try:
            io.tool_output(cls._manager(coder).get_skills_list_formatted())
        except Exception as err:
            io.tool_error(f"Error listing skills: {err}")

    @classmethod
    def _parse_args(cls, args: str):
        """Split optional leading flags from ``<skill-name> [extra instructions]``."""
        dry_run = False
        apply_turn = False
        list_only = False
        tokens = (args or "").strip().split()

        while tokens and tokens[0] in _FLAGS:
            flag = tokens.pop(0)
            if flag == "--dry-run":
                dry_run = True
            elif flag == "--apply":
                apply_turn = True
            elif flag == "--list":
                list_only = True

        if not tokens:
            return dry_run, apply_turn, list_only, "", ""

        return dry_run, apply_turn, list_only, tokens[0], " ".join(tokens[1:]).strip()

    @classmethod
    async def execute(cls, io, coder, args, **kwargs):
        """Invoke a skill once against the current conversation context."""
        dry_run, apply_turn, list_only, skill_name, extra = cls._parse_args(args)

        if list_only:
            cls._print_available_skills(io, coder)
            return None

        if not skill_name:
            io.tool_output(
                "Usage: /use-skill [--list|--dry-run|--apply] <skill-name> [extra instructions]"
            )
            cls._print_available_skills(io, coder)
            return None

        if dry_run and apply_turn:
            io.tool_error("Choose either --dry-run or --apply, not both.")
            return None

        manager = cls._manager(coder)
        skill = manager.get_skill_content(skill_name)
        if not skill:
            if skill_name == "list" and not extra:
                cls._print_available_skills(io, coder)
                return None
            io.tool_error(f"Skill '{skill_name}' not found.")
            return None

        prompt = (
            f"# Skill Task: {skill.metadata.name}\n\n{manager.format_active_skill_message(skill)}"
        )
        if extra:
            prompt += f"\n\n## Additional Context\n\n{extra}"

        if dry_run:
            io.tool_output(f"[dry-run] Prompt for /use-skill {skill_name}:\n\n{prompt}")
            return prompt

        if apply_turn:
            io.tool_output(f"Applying skill '{skill_name}' for this turn...")
            await coder.run_one(prompt, preproc=False)
            return None

        model = getattr(coder, "main_model", None) or getattr(coder, "weak_model", None)
        if model is None:
            io.tool_error("No model is configured for /use-skill.")
            return None

        # True single-invocation: reuse the exact conversation prefix for prompt
        # cache hits without mutating DONE history or _loaded_skills.
        messages = list(coder.format_chat_chunks())
        messages.append({"role": "user", "content": prompt})

        try:
            response, _ = await model.simple_send_with_retries(
                messages, coder=coder, include_tools=False
            )
        except Exception as err:
            io.tool_error(f"Error invoking skill '{skill_name}': {err}")
            return None

        text = str(response or "").strip()
        if not text:
            io.tool_error("Model returned an empty response.")
            return None

        io.assistant_output(text)
        return text

    @classmethod
    def get_completions(cls, io, coder, args) -> List[str]:
        """Complete optional leading flags, then skill names."""
        raw = args or ""
        if not raw or raw.endswith(" "):
            completed, current = raw.split(), ""
        else:
            head, _, current = raw.rpartition(" ")
            completed = head.split()

        if "--list" in completed or any(token not in _FLAGS for token in completed):
            return []

        candidates: List[str] = []
        if not completed:
            candidates.extend(_FLAGS)

        try:
            candidates.extend(sorted(s.name for s in cls._manager(coder).find_skills()))
        except Exception:
            pass

        return [c for c in candidates if c.startswith(current)]

    @classmethod
    def get_help(cls) -> str:
        """Get help text for the use-skill command."""
        help_text = super().get_help()
        help_text += "\nUsage:\n"
        help_text += "  /use-skill <skill-name> [extra instructions]\n"
        help_text += "  /use-skill --list\n"
        help_text += "  /use-skill --dry-run <skill-name> [extra instructions]\n"
        help_text += "  /use-skill --apply <skill-name> [extra instructions]\n"
        help_text += "\nModes:\n"
        help_text += "  default    Send once using current chat context without mutating history.\n"
        help_text += "  --list     List all discoverable skills and their paths.\n"
        help_text += "  --dry-run  Show the assembled prompt without calling the model.\n"
        help_text += "  --apply    Run through the active coder turn so edits/history apply.\n"
        help_text += "\nExamples:\n"
        help_text += "  /use-skill --list\n"
        help_text += "  /use-skill catch-up\n"
        help_text += "  /use-skill catch-up focus on the pending PR changes\n"
        help_text += "  /use-skill --dry-run catch-up\n"
        return help_text
