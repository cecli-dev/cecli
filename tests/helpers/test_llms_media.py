"""Canonical media part normalization and per-domain media emitters."""

from cecli.helpers.llms.config import resolve_model_config
from cecli.helpers.llms.domains.bedrock import bedrock_payload
from cecli.helpers.llms.domains.chat import chat_payload
from cecli.helpers.llms.domains.gemini import gemini_payload
from cecli.helpers.llms.domains.interactions import interactions_payload
from cecli.helpers.llms.domains.messages import anthropic_payload
from cecli.helpers.llms.domains.responses import responses_payload
from cecli.helpers.llms.media import media_emit, media_ref
from cecli.utils import classify_media_file

AUDIO_DATA = "data:audio/wav;base64,YXVkaW8="
VIDEO_DATA = "data:video/mp4;base64,dmlkZW8="
PDF_DATA = "data:application/pdf;base64,cGRm"
IMAGE_DATA = "data:image/png;base64,cG5n"


def _audio_part():
    return {"type": "audio_url", "audio_url": {"url": AUDIO_DATA, "format": "wav"}}


def _video_part():
    return {"type": "video_url", "video_url": {"url": VIDEO_DATA, "format": "mp4"}}


def _file_part():
    return {
        "type": "file_url",
        "file_url": {"url": PDF_DATA, "filename": "doc.pdf", "format": "pdf"},
    }


def _user(content):
    return [{"role": "user", "content": content}]


def test_classify_media_file_covers_all_kinds():
    assert classify_media_file("a.png") == "image"
    assert classify_media_file("a.mp3") == "audio"
    assert classify_media_file("a.mp4") == "video"
    assert classify_media_file("a.pdf") == "file"
    assert classify_media_file("a.py") is None


def test_media_ref_normalizes_canonical_parts():
    audio = media_ref(_audio_part())
    assert audio.kind == "audio"
    assert audio.data == "YXVkaW8="
    assert audio.mime_type == "audio/wav"

    video = media_ref(_video_part())
    assert video.kind == "video"
    assert video.format == "mp4"

    document = media_ref(_file_part())
    assert document.kind == "file"
    assert document.filename == "doc.pdf"


def test_media_emit_declines_unknown_kinds():
    emitters = {"image": lambda ref: [{"type": "image"}]}
    assert media_emit(_audio_part(), emitters) is None
    assert media_emit({"type": "hologram_url"}, emitters) is None


def test_gemini_audio_and_video_become_inline_data():
    resolved = resolve_model_config("gemini/gemini-3-flash-preview")
    payload = gemini_payload(resolved, _user([_audio_part(), _video_part()]), None, {})
    parts = payload["contents"][0]["parts"]
    assert parts[0] == {"inlineData": {"mimeType": "audio/wav", "data": "YXVkaW8="}}
    assert parts[1] == {"inlineData": {"mimeType": "video/mp4", "data": "dmlkZW8="}}


def test_interactions_uses_flat_content_blocks():
    resolved = resolve_model_config("gemini/gemini-4-flash-preview")
    payload = interactions_payload(resolved, _user([_audio_part(), _file_part()]), None, {})
    blocks = payload["input"][0]["content"]
    assert blocks[0] == {"type": "audio", "mime_type": "audio/wav", "data": "YXVkaW8="}
    assert blocks[1]["type"] == "document"


def test_interactions_declines_unregistered_http_uri():
    resolved = resolve_model_config("gemini/gemini-4-flash-preview")
    msgs = _user([{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}])
    payload = interactions_payload(resolved, msgs, None, {})
    block = payload["input"][0]["content"][0]
    assert block["type"] == "text"
    assert "Unsupported image input" in block["text"]


def test_responses_declines_audio_but_accepts_pdf():
    resolved = resolve_model_config("openai/gpt-5.6-luna")
    payload = responses_payload(resolved, _user([_audio_part(), _file_part()]), None, False, {})
    content = payload["input"][0]["content"]
    assert content[0]["type"] == "input_text"
    assert "Unsupported audio input" in content[0]["text"]
    assert content[1] == {
        "type": "input_file",
        "filename": "doc.pdf",
        "file_data": PDF_DATA,
    }


def test_anthropic_routes_legacy_pdf_to_document():
    resolved = resolve_model_config("claude-sonnet-5")
    msgs = _user([{"type": "image_url", "image_url": {"url": PDF_DATA}}])
    payload = anthropic_payload(resolved, msgs, None, False, {})
    block = payload["messages"][0]["content"][0]
    assert block["type"] == "document"
    assert block["source"] == {
        "type": "base64",
        "media_type": "application/pdf",
        "data": "cGRm",
    }


def test_bedrock_base64_encodes_and_normalizes_formats():
    payload = bedrock_payload({}, _user([_audio_part()]), None, {})
    block = payload["messages"][0]["content"][0]
    assert block["audio"]["format"] == "wav"
    assert isinstance(block["audio"]["source"]["bytes"], str)


def test_chat_openai_audio_and_deepseek_fallback():
    openai = resolve_model_config("openai/gpt-4o")
    payload = chat_payload(openai, _user([_audio_part()]), None, False, {})
    part = payload["messages"][0]["content"][0]
    assert part == {"type": "input_audio", "input_audio": {"data": "YXVkaW8=", "format": "wav"}}

    deepseek = resolve_model_config("deepseek/deepseek-v4-flash")
    payload = chat_payload(deepseek, _user([_audio_part()]), None, False, {})
    part = payload["messages"][0]["content"][0]
    assert part["type"] == "text"
    assert "Unsupported audio input" in part["text"]


def test_chat_images_still_pass_through():
    deepseek = resolve_model_config("deepseek/deepseek-v4-flash")
    image = {"type": "image_url", "image_url": {"url": IMAGE_DATA}}
    payload = chat_payload(deepseek, _user([image]), None, False, {})
    assert payload["messages"][0]["content"][0] == image
