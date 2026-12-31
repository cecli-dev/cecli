"""Tests for the fast decision-model PlanRouter state machine."""

from __future__ import annotations

from types import SimpleNamespace

from cecli.helpers.computer_use import (  # LalcLocator removed
    FakeScreenBackend,
    GoalLoop,
    GoalRequest,
    GoalState,
    Point,
    ScreenFrame,
)
from cecli.helpers.computer_use.planner import _normalize_action_object
from cecli.helpers.computer_use.router import ActivePlan, PlanRouter, RouteDecision
from cecli.utils import IncrementalJsonExtractor
from tests.computer_use._fake_locator import FakeLocator as LalcLocator


def test_extractor_normalizes_plan_objects_with_or_without_type():
    extractor = IncrementalJsonExtractor(normalizer=_normalize_action_object)
    emitted = extractor.feed(
        'Planning ahead: {"steps":["Open File","Save"],"targets":["File menu","Save button"],'
        '"values":{"name":"report.txt"}}'
    )
    assert emitted == [
        {
            "type": "plan",
            "steps": ["Open File", "Save"],
            "targets": ["File menu", "Save button"],
            "values": {"name": "report.txt"},
        }
    ]


def test_goal_loop_routes_plan_with_single_planner_call():
    backend = FakeScreenBackend(width=40, height=40)
    planner_calls = 0

    def planner(_state):
        nonlocal planner_calls
        planner_calls += 1
        return {
            "type": "plan",
            "steps": ["Open File", "Click Save"],
            "targets": ["File menu", "Save button"],
        }

    decisions = [
        RouteDecision(
            route="click", target="File menu", confidence=0.9, input_tokens=10, output_tokens=2
        ),
        RouteDecision(route="next_step", confidence=0.95, input_tokens=10, output_tokens=2),
        RouteDecision(
            route="click", target="Save button", confidence=0.92, input_tokens=10, output_tokens=2
        ),
        RouteDecision(route="done", confidence=0.99, input_tokens=10, output_tokens=2),
    ]
    seen_steps = []

    def route_fn(_state, plan):
        seen_steps.append(plan.step_index)
        return decisions.pop(0)

    loop = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(
            locate_fn=lambda frame, desc: Point(8, 9) if "File" in desc else Point(20, 22)
        ),
        router=PlanRouter(route_fn=route_fn),
    )
    result = loop.run(GoalRequest(goal="save file", success_criteria="saved", max_steps=10))
    assert result.status == "completed"
    assert planner_calls == 1
    assert seen_steps == [0, 0, 1, 1]
    assert result.usage["router_calls"] == 4
    assert result.usage["router_input_tokens"] == 40
    assert result.usage["router_output_tokens"] == 8
    assert result.steps[0].resolved_point == Point(8, 9)
    assert result.steps[1].resolved_point == Point(20, 22)


def test_goal_loop_escalates_back_to_planner_on_replan_and_step_cap():
    backend = FakeScreenBackend(width=30, height=30)
    replies = [
        {"type": "plan", "steps": ["Click button"], "targets": ["Button"]},
        {"type": "done", "summary": "recovered by planner"},
    ]

    def planner(_state):
        return replies.pop(0)

    router = PlanRouter(
        route_fn=lambda _state, _plan: RouteDecision(
            route="click", target="Button", confidence=0.9
        ),
        max_actions_per_step=2,
    )
    loop = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=lambda frame, desc: Point(3, 4)),
        router=router,
    )
    result = loop.run(GoalRequest(goal="recover", success_criteria="done", max_steps=10))
    assert result.status == "completed"
    assert result.summary == "recovered by planner"
    assert result.usage["planner_calls"] == 2
    assert result.usage["router_calls"] == 3


def test_plan_router_evaluates_route_and_target_in_one_decisions_call():
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (20, 20), (100, 120, 140)).save(buf, format="PNG")
    frame = ScreenFrame(frame_id="f1", png=buf.getvalue(), width=20, height=20)
    state = GoalState(
        goal="save",
        success_criteria="saved",
        app=None,
        inputs=None,
        step=1,
        max_steps=10,
        frame=frame,
    )
    plan = ActivePlan(steps=["Click Save"], targets=["Cancel", "Save"])
    seen_questions = {}

    class _FakeClient:
        async def evaluate(self, _state, questions):
            seen_questions.update(questions)
            return SimpleNamespace(
                answers={
                    "route": SimpleNamespace(choice="click", confidence=0.88),
                    "target": SimpleNamespace(choice="t1", confidence=0.91),
                },
                usage={"input_tokens": 15, "output_tokens": 3},
            )

    locator = SimpleNamespace(_lalc=SimpleNamespace(client=_FakeClient()))
    router = PlanRouter()
    decision = router.route(state, plan, locator=locator)
    assert set(seen_questions.keys()) == {"route", "target"}
    assert decision.route == "click"
    assert decision.target == "Save"
    assert decision.confidence == 0.88
    assert decision.input_tokens == 15
    assert decision.output_tokens == 3


def test_goal_loop_rejects_premature_done_and_flushes_stream():
    backend = FakeScreenBackend(width=30, height=30)
    finish_calls = 0

    class _FakePlanner:
        def __init__(self):
            self.calls = 0
            self.stream_stats = {"a_started": 1, "b_started": 0, "a_hits": 1}

        def next_action(self, state):
            self.calls += 1

            if self.calls == 1:
                return {"type": "done", "summary": "copied post 1"}

            assert state.last_action is not None
            assert "Premature done rejected" in str(state.last_action.get("message", ""))
            return {"type": "done", "summary": "all done now"}

        def finish_stream(self):
            nonlocal finish_calls
            finish_calls += 1

    checks = [False, True]
    loop = GoalLoop(
        backend=backend,
        planner=_FakePlanner(),
        locator=LalcLocator(locate_fn=lambda frame, desc: Point(5, 5)),
        verify_done_fn=lambda _frame, _req: (checks.pop(0), 12, 3),
    )
    result = loop.run(
        GoalRequest(goal="copy 2 posts to notepad", success_criteria="both pasted", max_steps=6)
    )
    assert result.status == "completed"
    assert result.summary == "all done now"
    assert len(result.steps) == 2
    assert result.steps[0].status == "rejected"
    assert finish_calls >= 1
    assert result.usage["planner_stream_a_started"] == 1
    assert result.usage["planner_stream_a_hits"] == 1


def test_build_step_content_includes_goal_reminder_when_header_omitted():
    from cecli.helpers.computer_use.coder_planner import _build_step_content

    state = GoalState(
        goal="copy 2 reddit comments into notepad",
        success_criteria="both comments pasted in notepad",
        app=None,
        inputs=None,
        step=5,
        max_steps=4096,
    )
    content = _build_step_content(state, include_header=False)
    text = content[0]["text"]
    assert "Goal reminder: copy 2 reddit comments into notepad" in text
    assert "Success criteria: both comments pasted in notepad" in text


def test_streaming_last_usage_resets_every_step_no_triangular_accumulation():
    from cecli.helpers.computer_use import ComputerCoderPlanner

    class _TokenCoder:
        def __init__(self):
            import uuid

            self.uuid = uuid.uuid4().hex
            self.main_model = SimpleNamespace(system_prompt_prefix=None)
            self.total_tokens_sent = 0
            self.total_tokens_received = 0

        def reset_history(self):
            pass

    coder = _TokenCoder()

    async def stream_fn(_messages):
        coder.total_tokens_sent += 999
        coder.total_tokens_received += 2000
        yield (
            '{"type":"click","target":"Next"}',
            SimpleNamespace(usage=SimpleNamespace(prompt_tokens=100, completion_tokens=10)),
        )

    planner = ComputerCoderPlanner(coder, stream_fn=stream_fn, next_action_timeout_s=0.05)

    try:
        frame = ScreenFrame(frame_id="f1", png=b"", width=10, height=10)
        s1 = GoalState(
            goal="g", success_criteria="c", app=None, inputs=None, step=1, max_steps=5, frame=frame
        )
        s2 = GoalState(
            goal="g", success_criteria="c", app=None, inputs=None, step=2, max_steps=5, frame=frame
        )
        planner.next_action(s1)
        assert planner.last_usage == {"input_tokens": 100, "output_tokens": 10}
        planner.next_action(s2)
        assert planner.last_usage == {"input_tokens": 100, "output_tokens": 10}
    finally:
        planner.reset()


def test_goal_loop_done_gate_rejects_at_most_once():
    backend = FakeScreenBackend(width=30, height=30)
    calls = 0

    def planner(_state):
        nonlocal calls
        calls += 1
        return {"type": "done", "summary": f"attempt {calls}"}

    loop = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=lambda frame, desc: Point(5, 5)),
        verify_done_fn=lambda _frame, _req: (False, 5, 1),
    )
    result = loop.run(GoalRequest(goal="finish", success_criteria="done", max_steps=6))
    assert result.status == "completed"
    assert calls == 2
    assert result.steps[0].status == "rejected"
    assert result.steps[1].status == "done"


def test_goal_loop_redispatches_non_json_planner_errors_with_example():
    backend = FakeScreenBackend(width=30, height=30)
    calls = 0

    def planner(state):
        nonlocal calls
        calls += 1

        if calls == 1:
            raise ValueError(
                "Planner stream ended without a valid JSON action (finish_reason=stop)"
            )

        assert state.last_action is not None
        assert "add some JSON actions inline" in state.last_action["message"]
        assert '{"type":"click","target":"Save button"}' in state.last_action["message"]
        return {"type": "done", "summary": "recovered"}

    loop = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=lambda frame, desc: Point(5, 5)),
    )
    result = loop.run(GoalRequest(goal="finish", success_criteria="done", max_steps=6))
    assert result.status == "completed"
    assert result.summary == "recovered"
    assert calls == 2
    assert result.steps[0].status == "retry"
    assert result.steps[1].status == "done"


def test_goal_manager_saves_transcript_jsonl_by_default_and_respects_flag(tmp_path):
    import json

    from cecli.helpers.computer_use.config import ComputerUseSettings
    from cecli.helpers.computer_use.manager import ComputerGoalManager, ManagedGoal
    from cecli.helpers.computer_use.types import GoalRequest

    class _TmpCoder:
        def local_agent_folder(self, rel):
            return rel

        def abs_root_path(self, rel):
            return str(tmp_path / rel)

    settings_on = ComputerUseSettings(
        enabled=True,
        planner_model=None,
        planner_role="model",
        decisions_config=None,
        save_transcript=True,
    )
    mgr_on = ComputerGoalManager(coder=_TmpCoder(), settings=settings_on)
    rec_on = ManagedGoal(
        goal_id="goal-tx-on",
        request=GoalRequest(goal="test", success_criteria="ok"),
    )
    mgr_on._computer_planner = SimpleNamespace(
        last_response='{"type":"click"}',
        last_reasoning="I see the OK button and will click it.",
        stream_stats={},
    )
    observe_on = mgr_on._observer(rec_on)
    observe_on(
        "action_selected",
        {
            "step": 1,
            "frame_id": "frame-1",
            "active_window": "Untitled - Notepad",
            "windows": ["Untitled - Notepad"],
            "action": "click",
            "payload": {"target": "OK"},
        },
    )
    transcript_path = tmp_path / "computer_use" / "goal-tx-on" / "transcript.jsonl"
    assert transcript_path.exists()
    row = json.loads(transcript_path.read_text(encoding="utf-8").strip())
    assert row["event"] == "action_selected"
    assert row["action"] == "click"
    assert row["frame_id"] == "frame-1"
    assert row["active_window"] == "Untitled - Notepad"
    assert row["windows"] == ["Untitled - Notepad"]
    assert row["planner_response"] == '{"type":"click"}'
    assert row["planner_reasoning"] == "I see the OK button and will click it."

    settings_off = ComputerUseSettings(
        enabled=True,
        planner_model=None,
        planner_role="model",
        decisions_config=None,
        save_transcript=False,
    )
    mgr_off = ComputerGoalManager(coder=_TmpCoder(), settings=settings_off)
    rec_off = ManagedGoal(
        goal_id="goal-tx-off",
        request=GoalRequest(goal="test", success_criteria="ok"),
    )
    observe_off = mgr_off._observer(rec_off)
    observe_off("action_selected", {"step": 1, "action": "click", "payload": {"target": "OK"}})
    assert not (tmp_path / "computer_use" / "goal-tx-off" / "transcript.jsonl").exists()

    settings_debug = ComputerUseSettings(
        enabled=True,
        planner_model=None,
        planner_role="model",
        decisions_config=None,
        debug=True,
        save_transcript=False,
    )
    mgr_debug = ComputerGoalManager(coder=_TmpCoder(), settings=settings_debug)
    rec_debug = ManagedGoal(
        goal_id="goal-tx-debug",
        request=GoalRequest(goal="test", success_criteria="ok"),
    )
    observe_debug = mgr_debug._observer(rec_debug)
    observe_debug("action_selected", {"step": 1, "action": "click", "payload": {"target": "OK"}})
    assert (tmp_path / "computer_use" / "goal-tx-debug" / "transcript.jsonl").exists()
