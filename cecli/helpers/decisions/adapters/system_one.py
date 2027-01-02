"""TypeSafe Jev / System One adapter."""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from .base import SYSTEM_ONE, BaseAdapter
from .common import canonical_type
from .media import collect_typesafe_assets, ensure_images_allowed


class SystemOneAdapter(BaseAdapter):
    """Speak ``POST {api_base}/v1/systemone``."""

    api = SYSTEM_ONE
    endpoint_path = "/v1/systemone"
    default_api_base = "http://127.0.0.1:8000"
    default_model_name = "von-latest"
    default_api_key_env = ("DECISIONS_API_KEY", "SYSTEM_ONE_API_KEY")
    base_url_env_vars = ("DECISIONS_API_BASE", "SYSTEM_ONE_API_BASE")
    model_env_vars = ("DECISIONS_MODEL", "SYSTEM_ONE_MODEL")

    def build_headers(
        self,
        api_key: Optional[str],
        extra_headers: Mapping[str, str],
        payload: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, str]:
        """Add the TypeSafe image flag when the request carries assets."""
        headers = super().build_headers(api_key, extra_headers, payload)

        if isinstance(payload, Mapping) and payload.get("assets"):
            headers["TypeSafe-Danger-Zone-Images"] = "true"

        return headers

    def build_payload(
        self,
        state: Any,
        questions: Mapping[str, Dict[str, Any]],
        model: str,
        supports_images: bool = True,
    ) -> Dict[str, Any]:
        """Build a ``state`` plus named ``questions`` map."""
        ensure_images_allowed(state, supports_images, "System One")
        ensure_images_allowed(questions, supports_images, "System One")
        assets: Dict[str, Dict[str, Any]] = {}

        payload: Dict[str, Any] = {
            "state": collect_typesafe_assets(state, assets, supports_images),
            "model": model,
            "questions": {
                str(question_id): _question(question, assets, supports_images)
                for question_id, question in questions.items()
            },
        }

        if assets:
            payload["assets"] = assets

        return payload


def _question(
    question: Mapping[str, Any],
    assets: Dict[str, Dict[str, Any]],
    supports_images: bool,
) -> Dict[str, Any]:
    """Translate one canonical question to the System One wire format."""
    wire = {
        key: collect_typesafe_assets(value, assets, supports_images)
        for key, value in question.items()
    }
    question_type = canonical_type(wire.get("type"))
    wire["type"] = "noul" if question_type == "predicate" else question_type

    return wire
