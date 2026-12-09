"""SampleFacts tool – sample the fact corpus for maintenance or topic review.

Accessible to the memorizer sub-agent (and workflows that explicitly allow it).
"""

from cecli.tools.utils.base_tool import BaseTool
from cecli.tools.utils.responses import ToolResponse


class Tool(BaseTool):
    NORM_NAME = "samplefacts"
    RESULT_TYPE = "list"
    TRACK_INVOCATIONS = False
    VALIDATIONS = {
        "maintenance": ["coerce_dict"],
        "by_topic": ["coerce_dict"],
    }
    SCHEMA = {
        "type": "function",
        "function": {
            "name": "SampleFacts",
            "description": (
                "Inspect the project fact corpus without guessing keywords. "
                "Set 'mode' to select which nested configuration object is active: "
                "'maintenance' (uses the 'maintenance' object) or 'by_topic' "
                "(uses the 'by_topic' object)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["maintenance", "by_topic"],
                        "description": (
                            "Required mode selector: 'maintenance' samples oldest/lowest-scoring, "
                            "newest, and random facts with similar neighbors; 'by_topic' returns "
                            "the newest and highest-scoring or most frequently accessed facts "
                            "grouped by tag/topic."
                        ),
                    },
                    "maintenance": {
                        "type": "object",
                        "description": "Parameters used when mode='maintenance'.",
                        "properties": {
                            "limit": {
                                "type": "integer",
                                "description": "Number of facts to sample (default 25).",
                            },
                            "tags": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Optional tag filter.",
                            },
                            "include_similar": {
                                "type": "boolean",
                                "description": (
                                    "Attach semantically similar neighbor facts from "
                                    "sqlite-vec (default true)."
                                ),
                            },
                        },
                    },
                    "by_topic": {
                        "type": "object",
                        "description": "Parameters used when mode='by_topic'.",
                        "properties": {
                            "per_topic": {
                                "type": "integer",
                                "description": "Max facts per topic (default 5).",
                            },
                            "only_unreviewed": {
                                "type": "boolean",
                                "description": (
                                    "Return only facts not yet reviewed or accessed again "
                                    "since their last review (default false)."
                                ),
                            },
                            "only_accessed": {
                                "type": "boolean",
                                "description": (
                                    "Return only facts that have been accessed at least once, "
                                    "except facts tagged 'failures' (default false)."
                                ),
                            },
                            "use_frequency_filter": {
                                "type": "boolean",
                                "description": (
                                    "Rank and select facts by access frequency within the "
                                    "current window (default false)."
                                ),
                            },
                            "top_limit": {
                                "type": "integer",
                                "description": (
                                    "Maximum facts selected across topics when frequency "
                                    "filtering is enabled (default 25)."
                                ),
                            },
                        },
                    },
                },
                "required": ["mode"],
            },
        },
    }

    @classmethod
    async def execute(cls, coder, **kwargs):
        from cecli.helpers.memory.utils import get_top_facts_by_topic, sample_facts

        response = ToolResponse(cls.NORM_NAME, result_type=cls.RESULT_TYPE)
        mode = kwargs.get("mode")

        if mode not in ("maintenance", "by_topic"):
            response.append_error("'mode' is required and must be 'maintenance' or 'by_topic'.")

            return response

        try:
            if mode == "by_topic":
                params = kwargs.get("by_topic") or {}

                if not isinstance(params, dict):
                    response.append_error("'by_topic' must be an object.")

                    return response

                per_topic = int(params.get("per_topic") or 5)
                grouped = get_top_facts_by_topic(
                    coder,
                    per_topic=per_topic,
                    only_unreviewed=bool(params.get("only_unreviewed", False)),
                    only_accessed=bool(params.get("only_accessed", False)),
                    use_frequency_filter=bool(params.get("use_frequency_filter", False)),
                    top_limit=int(params.get("top_limit") or 25),
                    track_pending=True,
                )

                for topic, facts in grouped.items():
                    response.append_result({"topic": topic, "facts": facts})

            else:
                params = kwargs.get("maintenance") or {}

                if not isinstance(params, dict):
                    response.append_error("'maintenance' must be an object.")

                    return response

                limit = int(params.get("limit") or 25)
                tags = params.get("tags") or None

                if isinstance(tags, str):
                    tags = [tags]

                include_similar = params.get("include_similar", True)
                samples = sample_facts(
                    coder,
                    limit=limit,
                    tags=tags,
                    include_similar=bool(include_similar),
                )

                for entry in samples:
                    response.append_result(entry)

        except Exception as exc:
            response.append_error(f"SampleFacts failed: {exc}")

        return response
