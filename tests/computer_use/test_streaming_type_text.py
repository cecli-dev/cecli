"""Unit tests for escape-aware incremental ``type_text`` extraction."""

from cecli.utils import IncrementalJsonExtractor, extract_partial_type_text


def test_extract_partial_type_text_plain_and_complete():
    assert extract_partial_type_text('{"type":"type_text","text":"Hello wor') == (
        "Hello wor",
        False,
    )
    assert extract_partial_type_text('{"type":"type_text","text":"Hello world"}') == (
        "Hello world",
        True,
    )


def test_extract_partial_type_text_escapes_and_truncation():
    assert extract_partial_type_text(r'{"type":"type_text","text":"a\nb\t\"c\\d\u0041') == (
        'a\nb\t"c\\dA',
        False,
    )
    assert extract_partial_type_text('{"type":"type_text","text":"line1\\') == (
        "line1",
        False,
    )
    assert extract_partial_type_text('{"type":"type_text","text":"hi\\u004') == (
        "hi",
        False,
    )


def test_extract_partial_type_text_non_typing_returns_none():
    assert extract_partial_type_text('{"type":"click","target":"Save"}') is None
    assert extract_partial_type_text('{"type":"type_text"}') is None
    assert extract_partial_type_text("plain thought text") is None


def test_incremental_extractor_peek_partial_type_text():
    extractor = IncrementalJsonExtractor()
    chunks = [
        '{"type":"type_text",',
        '"text":"Hi\\',
        "nworld",
        '!"}',
    ]
    seen = []

    for chunk in chunks:
        completed = extractor.feed(chunk)
        partial = extractor.peek_partial_type_text()

        if partial is not None:
            seen.append(partial)

        if completed:
            assert completed == [{"type": "type_text", "text": "Hi\nworld!"}]

    assert seen == [("Hi", False), ("Hi\nworld", False)]
