"""Google Gemini Decisions adapter."""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from .base import GEMINI, BaseAdapter
from .common import gemini_input, gemini_question


class GeminiAdapter(BaseAdapter):
    """Speak ``POST {api_base}/v1beta/decisions``."""

    api = GEMINI
    endpoint_path = "/v1beta/decisions"
    default_api_base = "https://generativelanguage.googleapis.com"
    default_model_name = "gemini-decision-1"
    default_api_key_env = ("DECISIONS_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")
    base_url_env_vars = (
        "DECISIONS_API_BASE",
        "GEMINI_API_BASE",
        "GOOGLE_GENAI_API_BASE",
    )
    model_env_vars = ("DECISIONS_MODEL", "GEMINI_MODEL")

    def build_headers(
        self,
        api_key: Optional[str],
        extra_headers: Mapping[str, str],
        payload: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, str]:
        """Use Gemini's ``x-goog-api-key`` header instead of bearer auth."""
        headers = {"Content-Type": "application/json"}

        if api_key:
            headers["x-goog-api-key"] = api_key

        headers.update(extra_headers)

        return headers

    def build_payload(
        self,
        state: Any,
        questions: Mapping[str, Dict[str, Any]],
        model: str,
        supports_images: bool = True,
    ) -> Dict[str, Any]:
        """Build an ``input`` plus a named ``questions`` map."""
        return {
            "input": gemini_input(state, supports_images=supports_images),
            "model": model,
            "questions": {
                str(question_id): gemini_question(
                    str(question_id), question, supports_images=supports_images
                )
                for question_id, question in questions.items()
            },
        }
