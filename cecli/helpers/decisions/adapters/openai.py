"""OpenAI Decisions adapter."""

from __future__ import annotations

from typing import Any, Dict, Mapping

from .base import OPENAI, BaseAdapter
from .common import openai_input, openai_question


class OpenAIAdapter(BaseAdapter):
    """Speak ``POST {api_base}/v1/decisions``."""

    api = OPENAI
    endpoint_path = "/v1/decisions"
    default_api_base = "https://api.openai.com"
    default_model_name = "gpt-6-luna"
    default_api_key_env = ("DECISIONS_API_KEY", "OPENAI_API_KEY")
    base_url_env_vars = ("DECISIONS_API_BASE", "OPENAI_BASE_URL", "OPENAI_API_BASE")
    model_env_vars = ("DECISIONS_MODEL", "OPENAI_MODEL")

    def build_payload(
        self,
        state: Any,
        questions: Mapping[str, Dict[str, Any]],
        model: str,
        supports_images: bool = True,
    ) -> Dict[str, Any]:
        """Build an ``input`` plus a ``questions`` array."""
        return {
            "input": openai_input(state, supports_images=supports_images),
            "model": model,
            "questions": [
                openai_question(str(question_id), question, supports_images=supports_images)
                for question_id, question in questions.items()
            ],
        }
