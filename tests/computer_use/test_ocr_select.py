import io
from types import SimpleNamespace

from PIL import Image

from cecli.helpers.computer_use.goal_loop import GoalLoop, GoalRequest
from cecli.helpers.computer_use.grounding.screen import FakeScreenBackend
from cecli.helpers.computer_use.planner.parsing import parse_planner_action
from cecli.helpers.ocr import OcrResult, extract_text_from_box


class SequencePlanner:
    def __init__(self, actions):
        self._actions = list(actions)

    def next_action(self, _state):
        return self._actions.pop(0)


def _make_png(width=200, height=100, color=(255, 255, 255)):
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")

    return buf.getvalue()


def test_extract_text_from_box_crops_swaps_and_clamps():
    seen_shapes = []

    def fake_engine(array):
        seen_shapes.append(array.shape)
        return SimpleNamespace(txts=("First line", "Second line"), boxes=[])

    png = _make_png(width=200, height=100)
    result = extract_text_from_box(png, [750, 800, 250, 200], engine=fake_engine)

    assert result.text == "First line\nSecond line"
    assert result.lines == ("First line", "Second line")
    assert seen_shapes == [(92, 132, 3)]


def test_extract_text_from_box_empty_region_returns_empty():
    png = _make_png(width=100, height=100)
    result = extract_text_from_box(png, [500, 500, 500, 500], engine=lambda _a: None)

    assert result.text == ""
    assert result.lines == ()


def test_parse_planner_action_expands_select_box_shorthand():
    assert parse_planner_action('{"select":[100,200,600,500]}') == {
        "type": "select",
        "box": [100, 200, 600, 500],
    }
    assert parse_planner_action('{"select":[10,20,30,40],"copy":false}') == {
        "type": "select",
        "box": [10, 20, 30, 40],
        "copy": False,
    }
    assert parse_planner_action(
        '{"select":{"box":[10,20,30,40],"target":"top comment","copy":false}}'
    ) == {
        "type": "select",
        "box": [10, 20, 30, 40],
        "target": "top comment",
        "copy": False,
    }


def test_goal_loop_select_copies_by_default_and_uses_native_crop(monkeypatch):
    seen_calls = []

    def fake_extract(png, box):
        seen_calls.append((png, box))
        return OcrResult(
            text="Copied comment text", lines=("Copied comment text",), elapsed_ms=12.5
        )

    monkeypatch.setattr("cecli.helpers.ocr.extract_text_from_box", fake_extract)

    backend = FakeScreenBackend(width=200, height=100)
    copied = []
    crop_boxes = []
    crop_png = _make_png(width=100, height=30)
    backend.set_clipboard_text = lambda text: copied.append(text) or True

    def fake_observe_crop(crop_box):
        crop_boxes.append(crop_box)
        return SimpleNamespace(png=crop_png, width=100, height=30)

    backend.observe_crop = fake_observe_crop

    planner = SequencePlanner(
        [
            {"type": "select", "box": [100, 200, 600, 500], "target": "comment"},
            {"type": "done"},
        ]
    )
    result = GoalLoop(backend=backend, planner=planner).run(
        GoalRequest(goal="g", success_criteria="c")
    )

    assert result.status == "completed"
    assert crop_boxes == [(4, 4, 136, 66)]
    assert seen_calls == [(crop_png, (0.0, 0.0, 1000.0, 1000.0))]
    assert copied == ["Copied comment text"]
    assert "Copied comment text" in result.steps[0].message
    assert "copied 19 char(s) to clipboard" in result.steps[0].message
    assert result.steps[0].action_input == {
        "box": [100.0, 200.0, 600.0, 500.0],
        "target": "comment",
    }


def test_goal_loop_select_copy_false_skips_clipboard(monkeypatch):
    monkeypatch.setattr(
        "cecli.helpers.ocr.extract_text_from_box",
        lambda _png, box: OcrResult(
            text="Read only text", lines=("Read only text",), elapsed_ms=10.0
        ),
    )

    backend = FakeScreenBackend(width=200, height=100)
    copied = []
    backend.set_clipboard_text = lambda text: copied.append(text) or True

    planner = SequencePlanner(
        [
            {"type": "select", "box": [100, 200, 600, 500], "target": "comment", "copy": False},
            {"type": "done"},
        ]
    )
    result = GoalLoop(backend=backend, planner=planner).run(
        GoalRequest(goal="g", success_criteria="c")
    )

    assert result.status == "completed"
    assert copied == []
    assert "Read only text" in result.steps[0].message
    assert "clipboard" not in result.steps[0].message
    assert result.steps[0].action_input == {
        "box": [100.0, 200.0, 600.0, 500.0],
        "target": "comment",
        "copy": False,
    }


def test_goal_loop_select_requires_valid_box():
    backend = FakeScreenBackend(width=200, height=100)
    planner = SequencePlanner(
        [
            {"type": "select", "box": [100, 200]},
            {"type": "done"},
        ]
    )
    result = GoalLoop(backend=backend, planner=planner).run(
        GoalRequest(goal="g", success_criteria="c")
    )

    assert result.steps[0].status == "error"
    assert "bounding box" in result.steps[0].message


def test_parse_inline_norm1000_clamps_out_of_bounds():
    from cecli.helpers.computer_use.goal_loop import _parse_inline_norm1000

    assert _parse_inline_norm1000(1104, 743) == (1000.0, 743.0)
    assert _parse_inline_norm1000(-20, 1500) == (0.0, 1000.0)
    assert _parse_inline_norm1000(float("nan"), 500) is None
    assert _parse_inline_norm1000(float("inf"), 500) is None


def test_goal_loop_select_scales_crop_box_from_frame_to_physical_pixels(monkeypatch):
    monkeypatch.setattr(
        "cecli.helpers.ocr.extract_text_from_box",
        lambda _png, _box: OcrResult(
            text="Sharp native text", lines=("Sharp native text",), elapsed_ms=8.0
        ),
    )

    backend = FakeScreenBackend(width=200, height=100)
    orig_observe = backend.observe
    crop_boxes = []
    crop_png = _make_png(width=200, height=60)

    def scaled_observe():
        frame = orig_observe()
        frame.scale = 0.5
        return frame

    def fake_observe_crop(crop_box):
        crop_boxes.append(crop_box)
        return SimpleNamespace(png=crop_png, width=200, height=60)

    backend.observe = scaled_observe
    backend.observe_crop = fake_observe_crop
    backend.set_clipboard_text = lambda _text: True

    planner = SequencePlanner(
        [
            {"type": "select", "box": [100, 200, 600, 500]},
            {"type": "done"},
        ]
    )
    result = GoalLoop(backend=backend, planner=planner).run(
        GoalRequest(goal="g", success_criteria="c")
    )

    assert result.status == "completed"
    assert crop_boxes == [(24, 24, 256, 116)]
    assert "OCR" not in result.steps[0].message
    assert "copied 17 char(s) to clipboard" in result.steps[0].message
