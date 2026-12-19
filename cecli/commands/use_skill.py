"""``/use-skill`` — single-invocation skill execution without tool calls."""

import json
from typing import List

from cecli.commands.utils.base_command import BaseCommand
from cecli.helpers import nested
from cecli.helpers.skills import SkillsManager

_FLAGS = ("--dry-run", "--apply")


class UseSkillCommand(BaseCommand):
    NORM_NAME = "use-skill"
    DESCRIPTION = "Invoke a skill once without adding it to standing context"
    show_completion_notification = True

    @classmethod
    def _manager(cls, coder):
        """Return the coder's SkillsManager, or a transient one for non-agent modes."""
        manager = getattr(coder, "skills_manager", None)
        if manager is not None:
            return manager

        directory_paths = []
        include_list = None
        exclude_list = None
        args = getattr(coder, "args", None)
        raw_config = getattr(args, "agent_config", None) if args is not None else None
        if raw_config:
            try:
                config = json.loads(raw_config)
                if isinstance(config, dict):
                    paths = nested.getter(config, "skills_paths", [])
                    directory_paths = paths if isinstance(paths, list) else ([paths] if paths else [])
                    inc = nested.getter(config, ["skills_includelist", "skills_whitelist"], None)
                    if inc:
                        include_list = inc if isinstance(inc, list) else [inc]
                    exc = nested.getter(config, ["skills_excludelist", "skills_blacklist"], None)
                    if exc:
                        exclude_list = exc if isinstance(exc, list) else [exc]
            except (json.JSONDecodeError, TypeError):
                pass

        root = getattr(coder, "root", None) or getattr(coder, "primary_root", None)
        return SkillsManager(
            directory_paths=directory_paths,
            include_list=include_list,
            exclude_list=exclude_list,
            root=root,
            coder=coder,
        )

    @classmethod
    def _parse_args(cls, args: str):
        """Split optional leading flags from ``<skill-name> [extra instructions]``."""
        dry_run = False
        apply_turn = False
        tokens = (args or "").strip().split()

        while tokens and tokens[0] in _FLAGS:
            flag = tokens.pop(0)
            if flag == "--dry-run":
                dry_run = True
            elif flag == "--apply":
                apply_turn = True

        if not tokens:
            return dry_run, apply_turn, "", ""

        return dry_run, apply_turn, tokens[0], " ".join(tokens[1:]).strip()

    @classmethod
    async def execute(cls, io, coder, args, **kwargs):
        """Invoke a skill once against the current conversation context."""
        dry_run, apply_turn, skill_name, extra = cls._parse_args(args)

        if not skill_name:
            io.tool_output("Usage: /use-skill [--dry-run|--apply] <skill-name> [extra instructions]")
            try:
                skills = cls._manager(coder).find_skills()
                if skills:
                    io.tool_output("Available skills: " + ", ".join(sorted(s.name for s in skills)))
            except Exception:
                pass
            return None

        if dry_run and apply_turn:
            io.tool_error("Choose either --dry-run or --apply, not both.")
            return None

        skill = cls._manager(coder).get_skill_content(skill_name)
        if not skill:
            io.tool_error(f"Skill '{skill_name}' not found.")
            return None

        prompt = f"# Skill Task: {skill.metadata.name}\n\n{skill.instructions}"
        if extra:
            prompt += f"\n\n## Additional Context\n\n{extra}"

        if dry_run:
            io.tool_output(f"[dry-run] Prompt for /use-skill {skill_name}:\n\n{prompt}")
            return prompt

        if apply_turn:
            io.tool_output(f"Applying skill '{skill_name}' for this turn...")
            await coder.generate(user_message=prompt, preproc=False)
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
            response, _ = await model.simple_send_with_retries(messages)
        except Exception as err:
            io.tool_error(f"Error invoking skill '{skill_name}': {err}")
            return None

        text = str(response or "").strip()
        if not text:
            io.tool_error("Model returned an empty response.")
            return None

        io.tool_output(text)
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

        if any(token not in _FLAGS for token in completed):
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
        help_text += "  /use-skill --dry-run <skill-name> [extra instructions]\n"
        help_text += "  /use-skill --apply <skill-name> [extra instructions]\n"
        help_text += "\nModes:\n"
        help_text += "  default    Send once using current chat context without mutating history.\n"
        help_text += "  --dry-run  Show the assembled prompt without calling the model.\n"
        help_text += "  --apply    Run through the active coder turn so edits/history apply.\n"
        help_text += "\nExamples:\n"
        help_text += "  /use-skill catch-up\n"
        help_text += "  /use-skill catch-up focus on the pending PR changes\n"
        help_text += "  /use-skill --dry-run catch-up\n"
        return help_text
