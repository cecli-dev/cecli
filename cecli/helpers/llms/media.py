"""Canonical non-text input parts shared by every llm domain adapter.

History stores media as OpenAI-compatible ``*_url`` content parts (see
``.cecli/plans/multi-modal/00-canonical-media-schema.md``). This module owns
the normalization (``media_ref``), the per-domain dispatch (``media_emit``),
the file -> part builder (``media_part_for_file``), and capability checks.
"""

from __future__ import annotations

import base64
import mimetypes
import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from cecli.decoding import safe_open
from cecli.utils import classify_media_file

from .utils import split_data_url

MEDIA_KINDS = ("image", "audio", "video", "file")

_PART_FIELD: Dict[str, str] = {
    "image": "image_url",
    "audio": "audio_url",
    "video": "video_url",
    "file": "file_url",
}
_PART_TYPE: Dict[str, str] = {field: kind for kind, field in _PART_FIELD.items()}

_CAPABILITY_KEYS: Dict[str, str] = {
    "image": "supports_vision",
    "audio": "supports_audio",
    "video": "supports_video",
}

_DEFAULT_MIME: Dict[str, str] = {
    "image": "image/png",
    "audio": "audio/wav",
    "video": "video/mp4",
    "file": "application/pdf",
}

_FORMAT_BY_MIME: Dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpeg",
    "image/jpg": "jpeg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
    "image/tiff": "tiff",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/ogg": "ogg",
    "audio/flac": "flac",
    "audio/webm": "webm",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/aac": "aac",
    "audio/opus": "opus",
    "audio/amr": "amr",
    "audio/x-ms-wma": "wma",
    "video/mp4": "mp4",
    "video/quicktime": "mov",
    "video/webm": "webm",
    "video/x-matroska": "mkv",
    "video/x-msvideo": "avi",
    "video/mpeg": "mpeg",
    "video/3gpp": "3gp",
    "video/ogg": "ogv",
    "application/pdf": "pdf",
}

MediaEmitter = Callable[["MediaRef"], Optional[List[Dict[str, Any]]]]


@dataclass(frozen=True)
class MediaRef:
    """Normalized view of one canonical media part."""

    kind: str
    url: str
    mime_type: Optional[str] = None
    data: Optional[str] = None
    is_data_url: bool = False
    format: Optional[str] = None
    filename: Optional[str] = None
    detail: Optional[str] = None
    file_id: Optional[str] = None

    @property
    def is_remote_uri(self) -> bool:
        """Whether ``url`` is a remote URI a provider may fetch directly."""
        return self.url.startswith(("http://", "https://", "gs://", "s3://"))

    @property
    def raw_bytes(self) -> Optional[bytes]:
        """Decoded base64 payload, or None when the part is URL-only."""
        if not self.data:
            return None

        try:
            return base64.b64decode(self.data)
        except Exception:
            return None


def media_ref(part: Any) -> Optional[MediaRef]:
    """Normalize a canonical or legacy OpenAI media part into a :class:`MediaRef`."""
    if not isinstance(part, dict):
        return None

    part_type = part.get("type")
    kind = _PART_TYPE.get(part_type)

    if kind:
        payload = part.get(_PART_FIELD[kind])
        payload = payload if isinstance(payload, dict) else {"url": payload}
        return _ref_from_url(
            kind,
            payload.get("url"),
            mime_type=_payload_mime(payload),
            format=payload.get("format"),
            filename=payload.get("filename"),
            detail=payload.get("detail"),
        )

    if part_type == "input_audio":
        return _ref_from_audio(part.get("input_audio"))

    if part_type == "input_image":
        payload = part.get("input_image")
        return _ref_from_image(payload)

    if part_type in ("input_file", "file"):
        payload = part.get(part_type) if part_type in part else part
        return _ref_from_file(payload if isinstance(payload, dict) else part)

    return None


def media_emit(part: Any, emitters: Dict[str, MediaEmitter]) -> Optional[List[Dict[str, Any]]]:
    """Translate one media part through ``emitters`` or return None to decline."""
    ref = media_ref(part)

    if ref is None:
        return None

    emitter = emitters.get(ref.kind)

    if emitter is None:
        return None

    return emitter(ref)


def media_part_for_file(
    file_path: str, detail: Optional[str] = None
) -> Optional[Tuple[Dict[str, Any], str, str]]:
    """Build a canonical media part for a file, returning ``(part, kind, mime)``."""
    kind = classify_media_file(file_path)

    if not kind:
        return None

    mime_type, _ = mimetypes.guess_type(str(file_path))
    mime_type = mime_type or _DEFAULT_MIME[kind]
    filename = os.path.basename(str(file_path))
    media_format = container_format(mime_type) or _extension(filename)

    with safe_open(str(file_path), "rb") as handle:
        encoded = base64.b64encode(handle.read()).decode("utf-8")

    data_url = f"data:{mime_type};base64,{encoded}"
    payload: Dict[str, Any] = {"url": data_url, "format": media_format or mime_type}

    if kind == "image":
        if detail:
            payload["detail"] = detail

    elif kind == "file":
        payload["filename"] = filename

    return {"type": _PART_FIELD[kind], _PART_FIELD[kind]: payload}, kind, mime_type


def supports_media(info: Optional[Dict[str, Any]], kind: str) -> bool:
    """Return whether a model metadata block advertises support for ``kind``."""
    info = info or {}

    if kind == "file":
        return bool(
            info.get("supports_file_input")
            or info.get("supports_pdf_input")
            or info.get("max_pdf_size_mb")
        )

    key = _CAPABILITY_KEYS.get(kind)
    return bool(info.get(key)) if key else False


def media_unsupported_message(
    info: Optional[Dict[str, Any]], file_path: str, model_name: str = "model"
) -> Optional[str]:
    """Return a user-facing error when ``file_path`` cannot be sent, else None."""
    kind = classify_media_file(file_path)

    if not kind or supports_media(info, kind):
        return None

    label = {"image": "images", "audio": "audio", "video": "video", "file": "documents"}
    return f"Cannot add {kind} file {file_path} as the {model_name} does not support {label[kind]}."


def container_format(mime_type: Optional[str]) -> Optional[str]:
    """Map a MIME type to the bare container/format string providers expect."""
    if not mime_type:
        return None

    return _FORMAT_BY_MIME.get(mime_type.split(";", 1)[0].strip().lower())


def media_fallback_text(part: Any) -> Optional[str]:
    """Return a short placeholder for a media part a domain cannot send.

    Avoids JSON-serializing base64 payloads into the prompt. Returns None for
    non-media parts so callers can keep their original JSON fallback.
    """
    ref = media_ref(part)

    if ref is None:
        return None

    location = f"{ref.mime_type or 'binary'} data" if ref.is_data_url else ref.url
    return f"[Unsupported {ref.kind} input: {location}]"


__all__ = [
    "MEDIA_KINDS",
    "MediaEmitter",
    "MediaRef",
    "container_format",
    "media_emit",
    "media_fallback_text",
    "media_part_for_file",
    "media_ref",
    "media_unsupported_message",
    "supports_media",
]


def _ref_from_url(
    kind: str,
    url: Any,
    mime_type: Optional[str] = None,
    format: Optional[str] = None,
    filename: Optional[str] = None,
    detail: Optional[str] = None,
    file_id: Optional[str] = None,
) -> Optional[MediaRef]:
    """Build a ref from a canonical URL/data-URL payload."""
    if not isinstance(url, str) or not url:
        return None

    data = None
    is_data_url = False
    parsed = split_data_url(url)

    if parsed:
        mime_type = mime_type or parsed[0]
        data = parsed[1]
        is_data_url = True

    elif url.startswith("data:"):
        mime_type = mime_type or _mime_from_data_header(url)

    return MediaRef(
        kind=kind,
        url=url,
        mime_type=mime_type,
        data=data,
        is_data_url=is_data_url,
        format=format or container_format(mime_type) or _format_from_url(url),
        filename=filename or _filename_from_url(url),
        detail=detail,
        file_id=file_id,
    )


def _ref_from_audio(payload: Any) -> Optional[MediaRef]:
    """Normalize an OpenAI ``input_audio`` payload (raw base64 + format)."""
    if not isinstance(payload, dict):
        return None

    data = payload.get("data")

    if not isinstance(data, str) or not data:
        return None

    audio_format = payload.get("format") or "wav"
    mime_type = f"audio/{audio_format}"
    url = data if data.startswith("data:") else f"data:{mime_type};base64,{data}"
    parsed = split_data_url(url)

    return MediaRef(
        kind="audio",
        url=url,
        mime_type=mime_type,
        data=parsed[1] if parsed else data,
        is_data_url=True,
        format=audio_format,
    )


def _ref_from_image(payload: Any) -> Optional[MediaRef]:
    """Normalize an OpenAI ``input_image`` payload."""
    if isinstance(payload, str):
        payload = {"image_url": payload}

    if not isinstance(payload, dict):
        return None

    url = payload.get("image_url") or payload.get("url")

    if isinstance(url, dict):
        url = url.get("url")

    return _ref_from_url("image", url, detail=payload.get("detail"))


def _ref_from_file(payload: Any) -> Optional[MediaRef]:
    """Normalize OpenAI ``input_file`` / ``file`` payloads."""
    if not isinstance(payload, dict):
        return None

    filename = payload.get("filename")
    file_id = payload.get("file_id")
    url = payload.get("file_url") or payload.get("file_data")

    if isinstance(url, str) and url and not url.startswith(("http", "data:")):
        mime_type, _ = mimetypes.guess_type(filename or "")
        mime_type = mime_type or _DEFAULT_MIME["file"]
        url = f"data:{mime_type};base64,{url}"

    ref = _ref_from_url("file", url, filename=filename, file_id=file_id)

    if ref is None and file_id:
        return MediaRef(kind="file", url="", filename=filename, file_id=file_id)

    return ref


def _payload_mime(payload: Dict[str, Any]) -> Optional[str]:
    """Extract an optional MIME hint from a canonical payload."""
    return payload.get("mime_type") or payload.get("mime")


def _mime_from_data_header(url: str) -> Optional[str]:
    """Read the MIME type from a non-base64 data URL header."""
    header = url[5:].split(",", 1)[0]
    return header.split(";", 1)[0] or None


def _format_from_url(url: str) -> Optional[str]:
    """Infer a container format from a URL path extension."""
    path = url.split("?", 1)[0].split("#", 1)[0]
    return _extension(path) or None


def _filename_from_url(url: str) -> Optional[str]:
    """Infer a filename from a non-data URL path."""
    if url.startswith("data:"):
        return None

    path = url.split("?", 1)[0].split("#", 1)[0]
    name = os.path.basename(path)
    return name or None


def _extension(path: str) -> Optional[str]:
    """Return a lowercase extension without the leading dot."""
    extension = os.path.splitext(path)[1].lstrip(".").lower()
    return extension or None
