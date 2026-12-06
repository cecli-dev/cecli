"""SearchFacts tool – full-text search across the Memorizer fact database.

Only accessible to the memorizer sub-agent.
"""

from cecli.tools.utils.base_tool import BaseTool
from cecli.tools.utils.responses import ToolResponse


class Tool(BaseTool):
    NORM_NAME = "searchfacts"
    RESULT_TYPE = "list"
    TRACK_INVOCATIONS = False
    VALIDATIONS = {
        "words": ["coerce_list"],
        "tags": ["coerce_list"],
    }
    SCHEMA = {
        "type": "function",
        "function": {
            "name": "SearchFacts",
            "description": (
                "Search the project fact database using keyword (FTS5), semantic "
                "(sqlite-vec), or hybrid retrieval. Supply 'words', 'query', and/or "
                "'tags' (at least one is required)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "words": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Keyword search terms matched as prefixes against "
                            "fact text using FTS5."
                        ),
                    },
                    "query": {
                        "type": "string",
                        "description": (
                            "Natural-language query for semantic/hybrid retrieval "
                            "across fact embeddings."
                        ),
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Optional tag filter. Only facts with at least one "
                            "of these tags are returned."
                        ),
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["hybrid", "keyword", "semantic"],
                        "description": (
                            "Retrieval mode: 'hybrid' (default, combines FTS5 "
                            "and sqlite-vec via RRF), 'keyword', or 'semantic'."
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of facts to return (default 20).",
                    },
                },
            },
        },
    }

    @classmethod
    async def execute(cls, coder, **kwargs):
        from cecli.helpers.memory.utils import search_facts

        response = ToolResponse(cls.NORM_NAME, result_type=cls.RESULT_TYPE)
        words = kwargs.get("words") or []
        query = kwargs.get("query") or ""
        tags = kwargs.get("tags") or None
        mode = kwargs.get("mode") or "hybrid"
        limit = kwargs.get("limit") or 20

        if not isinstance(words, list):
            words = []

        if not words and not query and not tags:
            response.append_error("Provide at least one of 'words', 'query', or 'tags'.")

            return response

        try:
            results = search_facts(
                coder,
                words=words,
                tags=tags,
                limit=int(limit),
                query=query or None,
                mode=mode,
            )

            for r in results:
                entry = {
                    "id_fact": r["id_fact"],
                    "fact": r["fact"],
                    "date": r["date"],
                    "tags": r["tags"],
                    "score": r.get("score", 1.0),
                    "access_count": r.get("access_count", 0),
                }

                if "similarity" in r and r["similarity"] is not None:
                    entry["similarity"] = round(float(r["similarity"]), 3)

                response.append_result(entry)

        except Exception as exc:
            response.append_error(f"SearchFacts failed: {exc}")

        return response
