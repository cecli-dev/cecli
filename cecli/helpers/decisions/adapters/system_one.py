"""TypeSafe Jev / System One adapter."""

from __future__ import annotations

from typing import Any, Dict, Mapping

from .base import SYSTEM_ONE, BaseAdapter
from .common import canonical_type


class SystemOneAdapter(BaseAdapter):
    """Speak ``POST {api_base}/v1/systemone``."""

    api = SYSTEM_ONE
    endpoint_path = "/v1/systemone"
    default_api_base = "http://127.0.0.1:8000"
    default_model_name = "von-latest"
    default_api_key_env = ("DECISIONS_API_KEY", "SYSTEM_ONE_API_KEY")
    base_url_env_vars = ("DECISIONS_API_BASE", "SYSTEM_ONE_API_BASE")
    model_env_vars = ("DECISIONS_MODEL", "SYSTEM_ONE_MODEL")

    def build_payload(
        self,
        state: Any,
        questions: Mapping[str, Dict[str, Any]],
        model: str,
    ) -> Dict[str, Any]:
        """Build a ``state`` plus named ``questions`` map."""
        return {
            "state": state,
            "model": model,
            "questions": {
                str(question_id): _question(question) for question_id, question in questions.items()
            },
        }


def _question(question: Mapping[str, Any]) -> Dict[str, Any]:
    """Translate one canonical question to the System One wire format."""
    wire = dict(question)
    question_type = canonical_type(wire.get("type"))
    wire["type"] = "noul" if question_type == "predicate" else question_type

    return wire
