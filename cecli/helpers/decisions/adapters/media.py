"""Canonical media helpers shared by the decision adapters.

Decision inputs arrive in cecli's canonical chat shape (``image_url`` content
parts, possibly wrapped in messages). Each dialect wants images in a different
wire shape, so this module owns the shared detection, capability gate and
per-dialect emitters.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Dict, Mapping, Optional

from cecli.helpers.llms.media import MediaRef, media_fallback_text, media_ref

_TYPESAFE_IMAGE_FORMATS = frozenset({"png", "jpg", "jpeg"})


def image_ref(part: Any) -> Optional[MediaRef]:
    """Return the image ref for a canonical, OpenAI or Gemini image part."""
    if not isinstance(part, Mapping):
        return None

    ref = media_ref(part)

    if ref is not None:
        return ref if ref.kind == "image" else None

    part_type = part.get("type")

    if part_type == "input_image":
        payload = part.get("input_image")
        detail = part.get("detail")

        if isinstance(payload, Mapping):
            payload = dict(payload)
            payload.setdefault("detail", detail)
        elif isinstance(payload, str):
            payload = {"url": payload, "detail": detail}
        else:
            url = _scalar_url(part.get("image_url") or part.get("url"))
            payload = {"url": url, "detail": detail}

        return media_ref({"type": "image_url", "image_url": payload})

    if part_type == "image":
        url = _scalar_url(part.get("uri") or part.get("url") or part.get("image_url"))

        if not url:
            data = part.get("data")

            if isinstance(data, str) and data:
                mime_type = part.get("mime_type") or part.get("mimeType") or "image/png"
                url = data if data.startswith("data:") else f"data:{mime_type};base64,{data}"

        return media_ref({"type": "image_url", "image_url": {"url": url}})

    return None


def contains_image(value: Any) -> bool:
    """Return whether *value* contains any image part at any nesting depth."""
    if image_ref(value) is not None:
        return True

    if isinstance(value, Mapping):
        return any(contains_image(item) for item in value.values())

    if isinstance(value, (list, tuple)):
        return any(contains_image(item) for item in value)

    return False


def ensure_images_allowed(value: Any, supports_images: bool, dialect: str) -> None:
    """Raise when *value* carries images but the decision config disables them."""
    if supports_images or not contains_image(value):
        return

    raise ValueError(
        f"{dialect} Decisions image inputs are disabled by the decisions config; "
        "set supports_images: true to send images."
    )


def media_placeholder(part: Any, ref: Optional[MediaRef] = None) -> str:
    """Return a short text placeholder for a media part a dialect cannot send."""
    placeholder = media_fallback_text(part)

    if placeholder:
        return placeholder

    ref = ref or image_ref(part) or media_ref(part)

    if ref is None:
        return json.dumps(part, ensure_ascii=False)

    location = f"{ref.mime_type or 'binary'} data" if ref.is_data_url else ref.url
    return f"[Unsupported {ref.kind} input: {location}]"


def openai_image_part(ref: MediaRef) -> Optional[Dict[str, Any]]:
    """Build an OpenAI Decisions ``input_image`` part for *ref*."""
    if not (ref.is_data_url or ref.url.startswith(("http://", "https://"))):
        return None

    part: Dict[str, Any] = {"type": "input_image", "image_url": ref.url}

    if ref.detail:
        part["detail"] = ref.detail

    return part


def gemini_image_block(ref: MediaRef) -> Optional[Dict[str, Any]]:
    """Build a Gemini Decisions image content block for *ref*."""
    if ref.is_data_url and ref.data:
        return {
            "type": "image",
            "mime_type": ref.mime_type or "image/png",
            "data": ref.data,
        }

    if ref.url.startswith(("http://", "https://")):
        block: Dict[str, Any] = {"type": "image", "uri": ref.url}

        if ref.mime_type:
            block["mime_type"] = ref.mime_type

        return block

    return None


def typesafe_image_asset(ref: MediaRef) -> Optional[Dict[str, Any]]:
    """Build a TypeSafe System One asset for *ref* (base64 JSON only)."""
    if not (ref.is_data_url and ref.data):
        return None

    image_format = (ref.format or "").lower()

    if image_format not in _TYPESAFE_IMAGE_FORMATS:
        return None

    return {"type": "image", "format": image_format, "data_base64": ref.data}


def typesafe_reference() -> str:
    """Return an opaque reference string for a TypeSafe asset."""
    return str(uuid.uuid4())


def collect_typesafe_assets(
    value: Any,
    assets: Dict[str, Dict[str, Any]],
    supports_images: bool,
) -> Any:
    """Replace images in *value* with asset references, filling *assets*."""
    ref = image_ref(value)

    if ref is not None:
        ensure_images_allowed(value, supports_images, "System One")
        asset = typesafe_image_asset(ref)

        if asset is None:
            return media_placeholder(value, ref)

        reference = typesafe_reference()
        assets[reference] = asset
        return reference

    if isinstance(value, Mapping):
        media = media_ref(value)

        if media is not None:
            return media_placeholder(value, media)

        return {
            key: collect_typesafe_assets(item, assets, supports_images)
            for key, item in value.items()
        }

    if isinstance(value, list):
        return [collect_typesafe_assets(item, assets, supports_images) for item in value]

    return value


def _scalar_url(value: Any) -> Optional[str]:
    """Return the URL string from a string or nested mapping payload."""
    if isinstance(value, str):
        return value or None

    if isinstance(value, Mapping):
        return _scalar_url(value.get("url"))

    return None
