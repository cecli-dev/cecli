"""ReplaceFacts tool – atomically add and/or remove facts.

Only accessible to the memorizer sub-agent.
"""

from cecli.tools.utils.base_tool import BaseTool
from cecli.tools.utils.responses import ToolResponse


class Tool(BaseTool):
    NORM_NAME = "replacefacts"
    RESULT_TYPE = "list"
    TRACK_INVOCATIONS = False
    VALIDATIONS = {
        "inserts": ["coerce_list"],
        "inserts[]": ["coerce_dict"],
        "deletes": ["coerce_list"],
    }
    SCHEMA = {
        "type": "function",
        "function": {
            "name": "ReplaceFacts",
            "description": (
                "Insert new facts (with optional tags and importance score) and/or "
                "delete stale, duplicate, or conflicting facts by id. Use this to "
                "keep the fact database clean and up-to-date."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "inserts": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "fact": {
                                    "type": "string",
                                    "description": "The fact text to store.",
                                },
                                "tags": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Optional tags to associate with the fact.",
                                },
                                "score": {
                                    "type": "number",
                                    "description": (
                                        "Optional importance score (default 1.0; "
                                        "use higher values like 1.5-3.0 for critical "
                                        "decisions or failure avoidances)."
                                    ),
                                },
                            },
                            "required": ["fact"],
                        },
                        "description": "Optional array of {fact, tags?, score?} objects to insert.",
                    },
                    "deletes": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": (
                            "Optional array of fact ids to remove (use ids "
                            "returned by SearchFacts or SampleFacts)."
                        ),
                    },
                },
            },
        },
    }

    @classmethod
    async def execute(cls, coder, **kwargs):
        from cecli.helpers.memory.utils import add_fact, remove_facts

        response = ToolResponse(cls.NORM_NAME, result_type=cls.RESULT_TYPE)
        inserts = kwargs.get("inserts") or []
        deletes = kwargs.get("deletes") or []

        if not isinstance(inserts, list):
            response.append_error("'inserts' must be an array of {fact, tags?, score?} objects.")

            return response

        if not isinstance(deletes, list):
            deletes = []

        if not inserts and not deletes:
            response.append_error("Provide at least one entry in 'inserts' or 'deletes'.")

            return response

        try:
            for item in inserts:
                if not isinstance(item, dict):
                    response.append_error(
                        "Each entry in 'inserts' must be an object with 'fact' and optional 'tags'."
                    )

                    continue

                fact = item.get("fact", "")

                if not fact:
                    continue

                tags = item.get("tags", [])

                if not isinstance(tags, list):
                    tags = []

                raw_score = item.get("score", 1.0)
                score = float(raw_score) if isinstance(raw_score, (int, float)) else 1.0

                id_fact = add_fact(coder, fact=fact, tags=tags, score=score)
                response.append_result({"id_fact": id_fact, "action": "inserted"})

            if deletes:
                cleaned = remove_facts(
                    coder, id_facts=[int(d) for d in deletes if isinstance(d, (int, float))]
                )

                response.append_result({"count": cleaned, "action": "deleted"})

        except Exception as exc:
            response.append_error(f"ReplaceFacts failed: {exc}")

        return response
