"""InjectMemory tool – surface relevant stored facts into the active agent's context.

Only accessible to the memorizer sub-agent.
"""

from cecli.tools.utils.base_tool import BaseTool
from cecli.tools.utils.responses import ToolResponse


class Tool(BaseTool):
    NORM_NAME = "injectmemory"
    RESULT_TYPE = "list"
    TRACK_INVOCATIONS = False
    VALIDATIONS = {
        "id_facts": ["coerce_list"],
    }
    SCHEMA = {
        "type": "function",
        "function": {
            "name": "InjectMemory",
            "description": (
                "Inject specific relevant facts (by id_fact) into the active "
                "primary agent's runtime context block. Use sparingly—only when "
                "the facts directly help avoid a failure, respect a preference, "
                "or inform the current task."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "id_facts": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Array of fact IDs (from SearchFacts) to inject.",
                    },
                    "reason": {
                        "type": "string",
                        "description": (
                            "Brief explanation of why these facts are relevant "
                            "to the current task."
                        ),
                    },
                },
                "required": ["id_facts"],
            },
        },
    }

    @classmethod
    async def execute(cls, coder, **kwargs):
        from cecli.helpers.memory.utils import inject_memory_facts, resolve_target_coder

        response = ToolResponse(cls.NORM_NAME, result_type=cls.RESULT_TYPE)
        id_facts = kwargs.get("id_facts") or []
        reason = kwargs.get("reason") or ""

        if not isinstance(id_facts, list) or not id_facts:
            response.append_error("'id_facts' must be a non-empty array of integers.")

            return response

        target_coder = resolve_target_coder(coder)

        if target_coder is None:
            response.append_error("Could not resolve active primary coder for memory injection.")

            return response

        try:
            parsed_ids = []

            for raw_id in id_facts:
                if isinstance(raw_id, bool):
                    continue

                try:
                    parsed_ids.append(int(raw_id))
                except (TypeError, ValueError):
                    continue
            injected = inject_memory_facts(target_coder, id_facts=parsed_ids, reason=reason)

            for item in injected:
                response.append_result(
                    {
                        "id_fact": item["id_fact"],
                        "fact": item["fact"],
                        "tags": item["tags"],
                        "action": "injected",
                    }
                )

            if not injected:
                response.append_result(
                    {"count": 0, "action": "skipped", "reason": "No new matching facts to inject."}
                )

        except Exception as exc:
            response.append_error(f"InjectMemory failed: {exc}")

        return response
