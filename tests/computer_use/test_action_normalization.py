"""Unit tests for canonical move action normalization and name variations."""

from __future__ import annotations

from cecli.helpers.computer_use.planner.parsing import parse_planner_action
from cecli.utils import extract_closed_target_description


def test_standalone_click_variants_normalize_to_move_with_then():
    cases = [
        ('{"type":"triple_click","target":"comment"}', "triple_click"),
        ('{"type":"triple-click","target":"comment"}', "triple_click"),
        ('{"type":"triple click","target":"comment"}', "triple_click"),
        ('{"type":"triple","target":"comment"}', "triple_click"),
        ('{"type":"double_click","target":"file"}', "double_click"),
        ('{"type":"double-click","target":"file"}', "double_click"),
        ('{"type":"double","target":"file"}', "double_click"),
        ('{"type":"right_click","target":"link"}', "right_click"),
        ('{"type":"right-click","target":"link"}', "right_click"),
        ('{"type":"right click","target":"link"}', "right_click"),
        ('{"type":"right","target":"link"}', "right_click"),
        ('{"type":"context-click","target":"link"}', "right_click"),
        ('{"type":"middle-click","target":"tab"}', "middle_click"),
        ('{"type":"left-click","target":"btn"}', "click"),
    ]

    for payload, expected_then in cases:
        parsed = parse_planner_action(payload)
        assert parsed["type"] == "move", payload
        assert parsed["then"] == expected_then, payload


def test_move_then_variants_normalize():
    for raw_then, expected_then in (
        ("right-click", "right_click"),
        ("right click", "right_click"),
        ("right", "right_click"),
        ("double-click", "double_click"),
        ("triple", "triple_click"),
        ("hover", "none"),
        ("left", "click"),
    ):
        parsed = parse_planner_action(f'{{"type":"move","target":"item","then":"{raw_then}"}}')
        assert parsed["type"] == "move"
        assert parsed["then"] == expected_then


def test_extract_closed_target_matches_click_variants():
    assert (
        extract_closed_target_description('{"type":"triple_click","target":"Top comment"')
        == "Top comment"
    )
    assert (
        extract_closed_target_description('{"type":"right-click","target":"Menu item"')
        == "Menu item"
    )
    assert extract_closed_target_description('{"type":"right","target":"Menu item"') == "Menu item"


def test_move_then_drag_normalizes_to_drag():
    parsed = parse_planner_action(
        '{"type":"move","target":"slider knob","then":"drag","end":"right edge"}'
    )
    assert parsed == {
        "type": "drag",
        "start": "slider knob",
        "end": "right edge",
    }

    parsed_with_start = parse_planner_action('{"type":"move","start":"a","then":"drag","end":"b"}')
    assert parsed_with_start == {"type": "drag", "start": "a", "end": "b"}


def test_compact_single_key_actions_and_top_level_array():
    assert parse_planner_action('{"click":"Save button"}') == {
        "type": "move",
        "target": "Save button",
        "then": "click",
    }
    assert parse_planner_action('{"triple":"Top comment"}') == {
        "type": "move",
        "target": "Top comment",
        "then": "triple_click",
    }
    assert parse_planner_action('{"wait":1500}') == {
        "type": "wait",
        "duration_ms": 1500,
    }
    assert parse_planner_action('{"drag":["a","b"]}') == {
        "type": "drag",
        "start": "a",
        "end": "b",
    }
    assert parse_planner_action('[{"focus":"Notepad"},{"key":"^v"},{"done":"copied"}]') == {
        "type": "batch",
        "actions": [
            {"type": "focus_window", "window": "Notepad"},
            {"type": "key", "keys": "^v"},
            {"type": "done", "summary": "copied"},
        ],
    }


def test_incremental_extractor_and_prefetch_on_compact_array():
    from cecli.helpers.computer_use.planner.parsing import normalize_action_object
    from cecli.utils import IncrementalJsonExtractor

    extractor = IncrementalJsonExtractor(normalizer=normalize_action_object)
    assert extractor.feed('[{"triple":"First ') == []
    assert extractor.peek_closed_target() is None
    assert extractor.feed('comment"},') == []
    assert extractor.peek_closed_target() == "First comment"
    emitted = extractor.feed('{"key":"^c"}]')
    assert emitted == [
        {
            "type": "batch",
            "actions": [
                {"type": "move", "target": "First comment", "then": "triple_click"},
                {"type": "key", "keys": "^c"},
            ],
        }
    ]
    assert extract_closed_target_description('[{"focus":"Chrome"},{"click":"Comments"') is None


def test_scroll_normalizes_to_move_and_allows_omitting_target():
    assert parse_planner_action('{"scroll":"down","amount":5}') == {
        "type": "move",
        "then": "scroll",
        "direction": "down",
        "amount": 5,
    }
    assert parse_planner_action('{"then":"scroll","direction":"up","amount":3}') == {
        "type": "move",
        "then": "scroll",
        "direction": "up",
        "amount": 3,
    }
    assert parse_planner_action(
        '{"type":"scroll","direction":"left","amount":2,"target":"pane"}'
    ) == {
        "type": "move",
        "then": "scroll",
        "direction": "left",
        "amount": 2,
        "target": "pane",
    }


def test_goal_loop_executes_targetless_move_scroll_at_cursor():
    from cecli.helpers.computer_use.goal_loop import GoalLoop
    from cecli.helpers.computer_use.grounding.screen import FakeScreenBackend
    from cecli.helpers.computer_use.types import GoalRequest, ScreenFrame

    backend = FakeScreenBackend(width=1000, height=1000)
    frame = ScreenFrame(frame_id="f1", png=b"\x89PNG", width=1000, height=1000)
    loop = GoalLoop(backend=backend, planner=None)
    step, stop = loop._execute_move(
        1,
        "move",
        {"type": "move", "then": "scroll", "direction": "down", "amount": 5},
        frame,
        GoalRequest(goal="scroll", success_criteria="done"),
        stop_check=lambda: None,
    )

    assert stop is None
    assert step.status == "ok"
    assert backend.actions[-1]["type"] == "scroll"
    assert backend.actions[-1]["direction"] == "down"
    assert backend.actions[-1]["amount"] == 5


def test_scroll_shorthand_amount_and_dict_variants():
    assert parse_planner_action('{"scroll":5,"direction":"down"}') == {
        "type": "move",
        "then": "scroll",
        "direction": "down",
        "amount": 5,
    }
    assert parse_planner_action('{"scroll":{"direction":"down","amount":5}}') == {
        "type": "move",
        "then": "scroll",
        "direction": "down",
        "amount": 5,
    }


def test_move_select_with_optional_copy():
    from cecli.helpers.computer_use.goal_loop import GoalLoop
    from cecli.helpers.computer_use.grounding.direct_vlm import LocatedPoint
    from cecli.helpers.computer_use.grounding.screen import FakeScreenBackend
    from cecli.helpers.computer_use.types import GoalRequest, ScreenFrame

    parsed = parse_planner_action(
        '{"move":"start of comment","then":"select","end":"end of comment","copy":true}'
    )
    assert parsed == {
        "type": "move",
        "target": "start of comment",
        "then": "select",
        "end": "end of comment",
        "copy": True,
    }

    backend = FakeScreenBackend(width=1000, height=1000)
    frame = ScreenFrame(frame_id="f1", png=b"\x89PNG", width=1000, height=1000)
    loop = GoalLoop(backend=backend, planner=None)
    loop._locate_target = lambda _f, desc, near_cursor=False: (
        LocatedPoint(x=100.0, y=200.0) if "start" in desc else LocatedPoint(x=600.0, y=500.0)
    )
    step, stop = loop._execute_move(
        1,
        "move",
        parsed,
        frame,
        GoalRequest(goal="select", success_criteria="done"),
        stop_check=lambda: None,
    )

    assert stop is None
    assert step.status == "ok"
    assert backend.actions == [
        {
            "type": "select",
            "start": {"x": 100, "y": 200},
            "end": {"x": 600, "y": 500},
        },
        {"type": "key", "keys": "^c"},
    ]


def test_move_unwraps_inline_xy_dict_and_pair():
    parsed_dict = parse_planner_action('{"move":{"x":426,"y":628},"then":"triple_click"}')
    assert parsed_dict == {"type": "move", "x": 426, "y": 628, "then": "triple_click"}

    parsed_pair = parse_planner_action('{"move":[420,574],"then":"click"}')
    assert parsed_pair == {"type": "move", "x": 420, "y": 574, "then": "click"}


def test_scroll_shorthand_pair_preserves_direction():
    origin = parse_planner_action('{"scroll":[0,0],"direction":"down","amount":10}')
    assert origin == {
        "type": "move",
        "then": "scroll",
        "direction": "down",
        "amount": 10,
    }

    positioned = parse_planner_action('{"scroll":[500,400],"direction":"up","amount":5}')
    assert positioned == {
        "type": "move",
        "then": "scroll",
        "x": 500,
        "y": 400,
        "direction": "up",
        "amount": 5,
    }
