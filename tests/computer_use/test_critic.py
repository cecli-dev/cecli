from __future__ import annotations

from cecli.helpers.computer_use.planner.content import build_step_content
from cecli.helpers.computer_use.planner.critic import (
    CriticFeedback,
    build_critic_messages,
    parse_critic_response,
    should_run_critic,
)
from cecli.helpers.computer_use.types import GoalState, ScreenFrame


def _make_state(**overrides) -> GoalState:
    defaults = dict(
        goal="Open Chrome and visit reddit.com",
        success_criteria="Reddit front page is visible",
        app=None,
        inputs=None,
        step=2,
        max_steps=20,
        scratchpad=[],
        last_action={"action": "key", "status": "ok", "message": "sent ^l"},
        frame=ScreenFrame(frame_id="f1", width=10, height=10, png=b""),
        active_window="Google Chrome",
        windows=["Google Chrome"],
    )
    defaults.update(overrides)
    return GoalState(**defaults)


def test_parse_critic_response_full_schema():
    raw = (
        '{"status": "off_track", "caution": "Active window is Run, not Chrome.", '
        '"locator": ["Chrome taskbar icon", "Run Cancel button"]}'
    )
    fb = parse_critic_response(raw)

    assert fb.status == "off_track"
    assert fb.caution == "Active window is Run, not Chrome."
    assert fb.locator == ("Chrome taskbar icon", "Run Cancel button")
    assert fb.has_signal() is True

    note = fb.format_for_prompt()
    assert note is not None
    assert "Critic off-track warning: Active window is Run, not Chrome." in note
    assert "Suggested targets to consider" not in note


def test_parse_critic_response_minimal_caution_and_locator():
    fb_caution = parse_critic_response({"caution": "Screen did not change."})
    assert fb_caution.status == "caution"
    assert fb_caution.has_signal() is True
    assert "Critic caution: Screen did not change." in (fb_caution.format_for_prompt() or "")

    fb_locator = parse_critic_response(
        {"locator": ["  Search bar  ", "search bar", "Submit", "Extra", "Fourth"]}
    )
    assert fb_locator.status == "ok"
    assert fb_locator.caution == ""
    assert fb_locator.locator == ("Search bar", "Submit", "Extra")
    assert fb_locator.has_signal() is False
    assert fb_locator.format_for_prompt() is None


def test_parse_critic_response_ok_and_malformed():
    fb_ok = parse_critic_response('{"status": "ok", "caution": "", "locator": []}')
    assert fb_ok == CriticFeedback(status="ok", caution="", locator=())
    assert fb_ok.has_signal() is False
    assert fb_ok.format_for_prompt() is None

    fb_bad = parse_critic_response("not json at all")
    assert fb_bad == CriticFeedback()
    assert fb_bad.has_signal() is False


def test_parse_critic_response_fenced_json():
    raw = '```json\n{"status": "caution", "caution": "Possible wrong tab.", "locator": ["Address bar"]}\n```'
    fb = parse_critic_response(raw)
    assert fb.status == "caution"
    assert fb.caution == "Possible wrong tab."
    assert fb.locator == ("Address bar",)


def test_should_run_critic_gating():
    assert should_run_critic(_make_state(last_action=None)) is False
    assert should_run_critic(_make_state(), last_active_window="Google Chrome") is False
    assert (
        should_run_critic(_make_state(active_window="Run"), last_active_window="Google Chrome")
        is True
    )
    assert (
        should_run_critic(_make_state(last_action={"action": "click", "screen_unchanged": True}))
        is True
    )
    assert (
        should_run_critic(
            _make_state(last_action={"action": "wait", "message": "skipped redundant wait"})
        )
        is True
    )
    assert (
        should_run_critic(_make_state(last_action={"action": "click", "status": "error"})) is True
    )


def test_build_critic_messages_and_content_injection():
    state = _make_state(active_window="Run")
    messages = build_critic_messages(state)
    assert len(messages) == 2
    assert messages[0]["role"] == "system"
    assert '"status"' in messages[0]["content"]
    assert '"caution"' in messages[0]["content"]
    assert '"locator"' not in messages[0]["content"]
    text = messages[1]["content"][0]["text"]
    assert "Active window: Run" in text
    assert "Goal: Open Chrome and visit reddit.com" in text

    content = build_step_content(
        state,
        critic_note="Critic off-track warning: Active window is Run, not Chrome.",
    )
    assert "Critic off-track warning: Active window is Run, not Chrome." in content[0]["text"]


def test_parse_critic_response_clear_flag_and_gating():
    fb_clear = parse_critic_response({"clear": True})
    assert fb_clear.status == "ok"
    assert fb_clear.clear is True
    assert fb_clear.has_signal() is True
    assert fb_clear.format_for_prompt() is None
    assert fb_clear.to_dict()["clear"] is True

    fb_str = parse_critic_response({"status": "ok", "clear": "true"})
    assert fb_str.clear is True

    fb_false = parse_critic_response({"status": "ok", "clear": False})
    assert fb_false.clear is False
    assert fb_false.has_signal() is False

    assert (
        should_run_critic(
            _make_state(last_action={"action": "click", "status": "ok", "message": "ok"}),
            last_active_window="Google Chrome",
            steps_since_clear=16,
            clear_threshold=16,
        )
        is True
    )
    assert (
        should_run_critic(
            _make_state(last_action={"action": "click", "status": "ok", "message": "ok"}),
            last_active_window="Google Chrome",
            steps_since_clear=10,
            clear_threshold=16,
        )
        is False
    )
    assert (
        should_run_critic(
            _make_state(
                last_action={"action": "key", "message": "clipboard: EMPTY (nothing copied)"}
            ),
            last_active_window="Google Chrome",
        )
        is True
    )
    assert (
        should_run_critic(
            _make_state(last_action={"action": "key", "message": "clipboard: UNCHANGED"}),
            last_active_window="Google Chrome",
        )
        is True
    )


def test_observer_logs_new_critic_feedback_once():
    from types import SimpleNamespace

    from cecli.helpers.computer_use.manager import ComputerGoalManager, ManagedGoal

    events = []
    manager = object.__new__(ComputerGoalManager)
    manager._condition = __import__("threading").Condition()
    fb = CriticFeedback(
        status="caution", caution="Window changed.", locator=("Search bar",), clear=False
    )
    manager._computer_planner = SimpleNamespace(
        last_response='{"type":"wait"}',
        last_reasoning="waiting",
        last_critic=fb,
        stream_stats={"critic_runs": 1, "critic_warnings": 1},
    )
    manager._append_transcript = lambda _rec, event, payload: events.append((event, payload))

    from cecli.helpers.computer_use.types import GoalRequest

    record = ManagedGoal(
        goal_id="g1",
        request=GoalRequest(goal="test", success_criteria="done", max_steps=10),
        status="running",
        phase="init",
    )
    observe = manager._observer(record)
    observe("action_selected", {"step": 1, "payload": {"type": "wait"}})
    observe("action_selected", {"step": 2, "payload": {"type": "wait"}})

    assert events[0][1]["critic_feedback"] == fb.to_dict()
    assert "critic_feedback" not in events[1][1]

    fb2 = CriticFeedback(status="ok", caution="", locator=(), clear=True)
    manager._computer_planner.last_critic = fb2
    observe("action_selected", {"step": 3, "payload": {"type": "click"}})
    assert events[2][1]["critic_feedback"] == fb2.to_dict()


def test_clear_countdown_and_every_turn_gating():
    from cecli.helpers.computer_use.planner.critic import (
        CRITIC_SYSTEM_PROMPT,
        clear_countdown_remaining,
    )

    assert '"clear":' in CRITIC_SYSTEM_PROMPT
    assert clear_countdown_remaining(15, 16) is None
    assert clear_countdown_remaining(16, 16) == 4
    assert clear_countdown_remaining(17, 16) == 3
    assert clear_countdown_remaining(18, 16) == 2
    assert clear_countdown_remaining(19, 16) == 1
    assert clear_countdown_remaining(20, 16) == 0
    assert clear_countdown_remaining(25, 16) == 0

    base = _make_state(last_action={"action": "click", "status": "ok", "message": "ok"})
    for step in (16, 17, 18, 19, 20):
        assert (
            should_run_critic(
                base,
                last_active_window="Google Chrome",
                steps_since_clear=step,
                clear_threshold=16,
            )
            is True
        )

    msgs_normal = build_critic_messages(
        base,
        clear_countdown=3,
        input_tokens=12345,
        steps_since_clear=17,
        clear_threshold=16,
    )
    normal_text = msgs_normal[1]["content"][0]["text"]
    assert "3 turns into the recommended clear window" in normal_text
    assert "Planner token usage: 12,345 input tokens" in normal_text
    assert "17 turns since last clear" in normal_text
    assert "aim to compact every 16 turns to keep token usage low" in normal_text

    msgs_final = build_critic_messages(base, clear_countdown=1)
    assert "at/past the recommended clear interval" in msgs_final[1]["content"][0]["text"]


def test_critic_does_not_force_clear_past_countdown():
    from cecli.helpers.computer_use.planner.coder import ComputerCoderPlanner
    from cecli.helpers.computer_use.planner.critic import WindowStateTracker

    planner = object.__new__(ComputerCoderPlanner)
    planner._window_state = WindowStateTracker()
    planner.critic_fn = (
        lambda _state: '{"status": "ok", "caution": "", "locator": [], "clear": false}'
    )
    planner._last_critic_window = "Google Chrome"
    planner._steps_since_compaction = 30
    planner.compaction_step_limit = 16
    planner.stream_stats = {"critic_runs": 0, "critic_warnings": 0, "bg_compactions_applied": 0}
    planner.last_critic = None
    planner._pending_critic = None
    compacted = []
    planner._compact_history = lambda: compacted.append(True) or True
    planner._persist_window_state = lambda: None

    planner._run_critic_sync(
        _make_state(last_action={"action": "click", "status": "ok", "message": "ok"})
    )

    assert planner.stream_stats["critic_runs"] == 1
    assert planner.stream_stats["bg_compactions_applied"] == 0
    assert planner._steps_since_compaction == 30
    assert compacted == []


def test_window_state_tracker_and_off_track_handoff():
    from cecli.helpers.computer_use.planner.critic import (
        WindowStateTracker,
        format_window_state,
    )

    tracker = WindowStateTracker(max_recent=3)
    tracker.record(_make_state(step=1, active_window="Run", windows=["Run", "Terminal"]))
    tracker.record(_make_state(step=2, active_window="Chrome", windows=["Chrome", "Terminal"]))
    tracker.record(_make_state(step=3, active_window="Chrome", windows=["Chrome", "Terminal"]))
    tracker.record(_make_state(step=4, active_window="Notepad", windows=["Notepad", "Chrome"]))
    tracker.record(
        _make_state(step=5, active_window="Save as", windows=["Save as", "Notepad", "Chrome"])
    )

    snap = tracker.snapshot()
    assert snap["step"] == 5
    assert snap["active_window"] == "Save as"
    assert snap["recent_windows"] == ["Chrome", "Notepad", "Save as"]

    note = format_window_state(snap)
    assert note is not None
    assert "Saved window state (step 5):" in note
    assert "active='Save as'" in note
    assert "Chrome -> Notepad -> Save as" in note

    fb_ok = CriticFeedback(status="ok", caution="", locator=())
    assert fb_ok.format_for_prompt(window_note=note) is None

    fb_off = CriticFeedback(status="off_track", caution="", locator=())
    assert fb_off.format_for_prompt(window_note=note) == note

    msgs = build_critic_messages(_make_state(), window_state=snap)
    assert "Saved window state (step 5):" in msgs[1]["content"][0]["text"]


def test_critic_feedback_metadata_header_and_sync_stamp():
    from cecli.helpers.computer_use.planner.coder import ComputerCoderPlanner
    from cecli.helpers.computer_use.planner.critic import WindowStateTracker

    meta_only = CriticFeedback(
        status="ok",
        caution="",
        locator=(),
        observed_step=5,
        observed_window="New Tab - Google Chrome",
        observed_ts="14:22:08",
    )
    assert meta_only.has_signal() is False
    assert meta_only.format_for_prompt() is None
    assert meta_only.to_dict()["observed_step"] == 5

    fb = CriticFeedback(
        status="caution",
        caution="Page still loading.",
        locator=("Reload button",),
        observed_step=5,
        observed_window="New Tab - Google Chrome",
        observed_ts="14:22:08",
    )
    note = fb.format_for_prompt()
    assert note is not None
    lines = note.splitlines()
    assert lines[0] == "[Critic review of step 5 | active='New Tab - Google Chrome' | 14:22:08]"
    assert "Critic caution: Page still loading." in note

    planner = object.__new__(ComputerCoderPlanner)
    planner._window_state = WindowStateTracker()
    planner.critic_fn = (
        lambda _state: '{"status": "caution", "caution": "Check window.", "locator": []}'
    )
    planner._last_critic_window = "Google Chrome"
    planner._steps_since_compaction = 0
    planner.compaction_step_limit = 16
    planner.stream_stats = {"critic_runs": 0, "critic_warnings": 0, "bg_compactions_applied": 0}
    planner.last_critic = None
    planner._pending_critic = None
    planner._compact_history = lambda: True
    planner._persist_window_state = lambda: None

    planner._run_critic_sync(_make_state(step=7, active_window="Run"))
    assert planner.last_critic is not None
    assert planner.last_critic.observed_step == 7
    assert planner.last_critic.observed_window == "Run"
    assert planner.last_critic.observed_ts is not None
    assert "step 7" in (planner._pending_critic.format_for_prompt() or "")


def test_critic_clear_respects_turn_floor_cooldown():
    from cecli.helpers.computer_use.planner.coder import ComputerCoderPlanner
    from cecli.helpers.computer_use.planner.critic import WindowStateTracker

    planner = object.__new__(ComputerCoderPlanner)
    planner._window_state = WindowStateTracker()
    planner.critic_fn = (
        lambda _state: '{"status": "ok", "caution": "", "locator": [], "clear": true}'
    )
    planner._last_critic_window = "Google Chrome"
    planner._steps_since_compaction = 4
    planner.compaction_step_limit = 16
    planner.stream_stats = {"critic_runs": 0, "critic_warnings": 0, "bg_compactions_applied": 0}
    planner.last_critic = None
    planner._pending_critic = None
    compacted = []
    planner._compact_history = lambda: compacted.append(True) or True
    planner._persist_window_state = lambda: None

    planner._run_critic_sync(_make_state(step=4, active_window="Run"))
    assert planner.stream_stats["bg_compactions_applied"] == 0
    assert planner._steps_since_compaction == 4
    assert compacted == []

    planner._steps_since_compaction = 16
    planner._run_critic_sync(_make_state(step=16, active_window="Google Chrome"))
    assert planner.stream_stats["bg_compactions_applied"] == 1
    assert planner._steps_since_compaction == 0
    assert compacted == [True]


def test_critic_done_review_and_grader_handoff():
    from cecli.helpers.computer_use.goal_loop import GoalLoop
    from cecli.helpers.computer_use.planner.coder import ComputerCoderPlanner
    from cecli.helpers.computer_use.types import GoalRequest

    fb = parse_critic_response(
        {"status": "ok", "done": True, "done_summary": "Both comments present."}
    )
    assert fb.done is True
    assert fb.done_summary == "Both comments present."
    assert fb.has_signal() is True
    assert fb.to_dict()["done"] is True
    assert fb.to_dict()["done_summary"] == "Both comments present."

    msgs = build_critic_messages(_make_state(), grader_note="Grader recommendation: NOT DONE yet.")
    assert "Grader recommendation: NOT DONE yet." in msgs[1]["content"][0]["text"]

    seen_notes = []
    planner = object.__new__(ComputerCoderPlanner)
    planner._pending_grader_note = None
    planner.stream_stats = {"critic_runs": 0, "critic_warnings": 0, "bg_compactions_applied": 0}
    planner.last_critic = None

    def fake_critic(_state):
        seen_notes.append(planner._pending_grader_note)
        return '{"status": "ok", "done": true, "done_summary": "Verified by critic."}'

    planner.critic_fn = fake_critic
    review = planner.review_done(
        _make_state(step=12, active_window="Notepad"),
        grader_verified=False,
        proposed_summary="All done.",
    )
    assert review is not None
    assert review.done is True
    assert review.done_summary == "Verified by critic."
    assert planner._pending_grader_note is None
    assert "NOT DONE yet" in (seen_notes[0] or "")

    loop = object.__new__(GoalLoop)
    loop.planner = planner
    grader_called = []
    loop._verify_goal_done = lambda _frame, _req: grader_called.append(True) or (False, 10, 0)
    loop._finish_planner_stream = lambda: None
    request = GoalRequest(goal="Copy comments", success_criteria="Both visible", max_steps=10)
    frame = ScreenFrame(frame_id="f1", width=10, height=10, png=b"")

    step_res, outcome = loop._execute_done(
        12,
        "done",
        {"type": "done", "summary": "All done."},
        frame,
        request,
        stop_check=lambda: None,
    )
    assert step_res.status == "done"
    assert outcome == ("completed", "Verified by critic.")
    assert grader_called == []

    planner.critic_fn = (
        lambda _state: '{"status": "caution", "caution": "Second comment missing.", "done": false}'
    )
    step_res_2, outcome_2 = loop._execute_done(
        13,
        "done",
        {"type": "done", "summary": "All done."},
        frame,
        request,
        stop_check=lambda: None,
    )
    assert step_res_2.status == "rejected"
    assert outcome_2 is None
    assert "Second comment missing." in step_res_2.message
    assert grader_called == []

    def raising_critic(_state):
        raise RuntimeError("critic unavailable")

    planner.critic_fn = raising_critic
    planner._compaction_count = 1
    step_res_3, outcome_3 = loop._execute_done(
        14,
        "done",
        {"type": "done", "summary": "All done."},
        frame,
        request,
        stop_check=lambda: None,
    )
    assert step_res_3.status == "done"
    assert outcome_3 == ("completed", "All done.")
    assert grader_called == []


def test_critic_receives_recent_actions_for_loop_detection():
    from cecli.helpers.computer_use.planner.coder import ComputerCoderPlanner
    from cecli.helpers.computer_use.planner.critic import (
        CRITIC_SYSTEM_PROMPT,
        WindowStateTracker,
    )

    assert "repeating the same recent action" in CRITIC_SYSTEM_PROMPT

    planner = object.__new__(ComputerCoderPlanner)
    planner._window_state = WindowStateTracker()
    planner._saved_window_state = None
    planner._recent_actions = []
    planner._steps_since_compaction = 0
    planner.compaction_step_limit = 16
    planner.last_usage = {"input_tokens": 0}
    planner._pending_grader_note = None

    planner._record_window_state(
        _make_state(step=56, last_action={"action": "click", "message": "first"})
    )
    planner._record_window_state(
        _make_state(step=57, last_action={"action": "batch", "message": "paste A"})
    )
    planner._record_window_state(
        _make_state(step=57, last_action={"action": "batch", "message": "paste A"})
    )
    planner._record_window_state(
        _make_state(step=58, last_action={"action": "batch", "message": "paste B"})
    )

    ctx = planner.critic_context(_make_state(step=58))
    assert len(ctx["recent_actions"]) == 2
    assert [e["step"] for e in ctx["recent_actions"]] == [56, 57]

    msgs = build_critic_messages(_make_state(step=58), recent_actions=ctx["recent_actions"])
    text = msgs[1]["content"][0]["text"]
    assert "Recent actions (oldest to newest):" in text
    assert "- step 56:" in text
    assert "- step 57:" in text
    assert "paste A" in text
    assert "paste B" in text


def test_critic_done_empty_caution_falls_back_to_grader():
    from cecli.helpers.computer_use.goal_loop import GoalLoop
    from cecli.helpers.computer_use.planner.coder import ComputerCoderPlanner
    from cecli.helpers.computer_use.types import GoalRequest

    planner = object.__new__(ComputerCoderPlanner)
    planner._pending_grader_note = None
    planner.stream_stats = {"critic_runs": 0, "critic_warnings": 0, "bg_compactions_applied": 0}
    planner.last_critic = None
    planner.critic_fn = lambda _state: '{"status": "ok", "caution": "", "done": false}'

    loop = object.__new__(GoalLoop)
    loop.planner = planner
    grader_called = []
    loop._verify_goal_done = lambda _frame, _req: grader_called.append(True) or (False, 10, 0)
    loop._finish_planner_stream = lambda: None
    request = GoalRequest(goal="Copy comments", success_criteria="Both visible", max_steps=10)
    frame = ScreenFrame(frame_id="f1", width=10, height=10, png=b"")

    step_res, outcome = loop._execute_done(
        15,
        "done",
        {"type": "done", "summary": "All done."},
        frame,
        request,
        stop_check=lambda: None,
    )
    assert step_res.status == "done"
    assert outcome == ("completed", "All done.")
    assert grader_called == []


def test_planner_reset_clears_stream_stats():
    from cecli.helpers.computer_use.planner.coder import ComputerCoderPlanner
    from cecli.helpers.computer_use.planner.critic import WindowStateTracker

    planner = object.__new__(ComputerCoderPlanner)
    planner.coder = object()
    planner._window_state = WindowStateTracker()
    planner.close_streams = lambda: None
    planner.stream_stats = {"a_started": 12, "critic_runs": 5, "bg_compactions_applied": 2}

    planner.reset()

    assert planner.stream_stats == {"a_started": 0, "critic_runs": 0, "bg_compactions_applied": 0}


def test_critic_note_drops_stale_window_warning():
    from cecli.helpers.computer_use.planner.coder import ComputerCoderPlanner
    from cecli.helpers.computer_use.planner.critic import WindowStateTracker

    planner = object.__new__(ComputerCoderPlanner)
    planner._window_state = WindowStateTracker()
    planner._saved_window_state = None
    planner._critic_task = None
    planner._window_state.record(_make_state(step=34, active_window="Untitled - Notepad"))
    planner._pending_critic = CriticFeedback(
        status="off_track",
        caution="Run dialog is launching Chrome again.",
        observed_step=33,
        observed_window="Run",
    )

    assert planner._consume_critic_note() is None

    planner._pending_critic = CriticFeedback(
        status="caution",
        caution="Document is still blank.",
        observed_step=34,
        observed_window="Untitled - Notepad",
    )
    note = planner._consume_critic_note()
    assert note is not None
    assert "Document is still blank." in note


def test_compact_history_hotswaps_ready_background_summary():
    from cecli.helpers.computer_use.planner.coder import ComputerCoderPlanner
    from cecli.helpers.conversation.service import ConversationService
    from cecli.helpers.conversation.tags import MessageTag
    from cecli.hooks.helpers import HookHelpers

    class FakeCoder:
        def __init__(self):
            self.uuid = "test-hotswap-uuid"
            self.main_model = None
            self.cur_messages = []

    coder = FakeCoder()
    manager = ConversationService.get_manager(coder)
    manager.clear_tag(MessageTag.CUR)
    HookHelpers.append_message(
        coder,
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "step 1"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,abc"}},
            ],
        },
        tag="cur",
    )
    HookHelpers.append_message(
        coder,
        {"role": "assistant", "content": '{"type":"click","target":"OK"}'},
        tag="cur",
    )
    HookHelpers.append_message(
        coder,
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "step 2"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,def"}},
            ],
        },
        tag="cur",
    )

    summarize_calls = []
    planner = object.__new__(ComputerCoderPlanner)
    planner.coder = coder
    planner._session_steps = 16
    planner._steps_since_compaction = 16
    planner._compaction_count = 0
    planner._pending_summary = None
    planner._summary_task = None
    planner._summary_cutoff = 0
    planner._ready_summary = ("READY-BG-SUMMARY", 2)
    planner.stream_stats = {"bg_compactions_applied": 0}
    planner._summarize_history = lambda *_a, **_kw: summarize_calls.append(True) or "SYNC"

    assert planner._compact_history() is True
    assert summarize_calls == []
    assert planner._pending_summary == "READY-BG-SUMMARY"
    assert planner.stream_stats["bg_compactions_applied"] == 0
    msgs = HookHelpers.get_messages(coder, tag="cur")
    assert len(msgs) == 3
    prefix_images = [
        part
        for msg in msgs[:2]
        if isinstance(msg.get("content"), list)
        for part in msg["content"]
        if part.get("type") == "image_url"
    ]
    tail_images = [
        part
        for msg in msgs[2:]
        if isinstance(msg.get("content"), list)
        for part in msg["content"]
        if part.get("type") == "image_url"
    ]
    assert prefix_images == []
    assert len(tail_images) == 1


def test_apply_completed_critic_defers_clear_and_skips_when_done():
    from cecli.helpers.computer_use.planner.coder import ComputerCoderPlanner

    class FakeDoneTask:
        def __init__(self, payload: str) -> None:
            self._payload = payload

        def done(self) -> bool:
            return True

        def result(self) -> str:
            return self._payload

    planner = object.__new__(ComputerCoderPlanner)
    planner._critic_task = FakeDoneTask('{"status": "ok", "caution": "", "clear": true}')
    planner._critic_task_meta = (16, "Google Chrome", "12:00:00")
    planner._last_emitted_type = "click"
    planner._steps_since_compaction = 16
    planner.compaction_step_limit = 16
    planner._deferred_clear = False
    planner._summary_task = None
    planner._ready_summary = None
    planner.stream_stats = {"critic_warnings": 0, "bg_compactions_applied": 0}
    started = []
    swapped = []
    persisted = []
    finished = []
    planner._start_background_summary = lambda: started.append(True)
    planner._harvest_background_summary = lambda: False
    planner._swap_ready_summary = lambda *, count_stat=True: swapped.append(count_stat) or bool(
        planner._ready_summary
    )
    planner._persist_window_state = lambda: persisted.append(True)
    planner.finish_stream = lambda: finished.append(True)
    planner._compact_history = lambda: (_ for _ in ()).throw(
        AssertionError("sync fallback should not run")
    )

    assert planner._apply_completed_critic() is True
    assert planner._deferred_clear is True
    assert started == [True]
    assert planner.stream_stats["bg_compactions_applied"] == 0

    planner._ready_summary = ("READY", 1)
    assert planner._apply_completed_critic() is False
    assert planner._deferred_clear is False
    assert swapped[-1] is False
    assert persisted == [True]
    assert finished == [True]
    assert planner._steps_since_compaction == 0
    assert planner.stream_stats["bg_compactions_applied"] == 1

    # Ignore clear on terminal done turn.
    planner._steps_since_compaction = 16
    planner._last_emitted_type = "done"
    planner._ready_summary = None
    planner._critic_task = FakeDoneTask('{"status": "ok", "caution": "", "clear": true}')
    started.clear()
    assert planner._apply_completed_critic() is True
    assert planner._deferred_clear is False
    assert started == []
    assert planner.stream_stats["bg_compactions_applied"] == 1


def test_done_review_prompt_image_first_and_omits_window_state():
    import io

    from PIL import Image

    from cecli.helpers.computer_use.planner.critic import (
        CRITIC_SYSTEM_PROMPT,
        DONE_REVIEW_SYSTEM_PROMPT,
    )

    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (0, 0, 0)).save(buf, format="PNG")
    state = _make_state(
        step=5,
        active_window="Editor",
        frame=ScreenFrame(frame_id="f1", png=buf.getvalue(), width=16, height=16),
    )

    bg_msgs = build_critic_messages(
        state,
        window_state={"step": 4, "active_window": "Old", "recent_windows": ["Old", "Editor"]},
        challenges=["old note"],
        is_done_review=False,
    )
    assert bg_msgs[0]["content"] == CRITIC_SYSTEM_PROMPT
    assert bg_msgs[1]["content"][0]["type"] == "image_url"
    assert "Saved window state" in bg_msgs[1]["content"][1]["text"]
    assert "old note" in bg_msgs[1]["content"][1]["text"]

    done_msgs = build_critic_messages(
        state,
        window_state={"step": 4, "active_window": "Old", "recent_windows": ["Old", "Editor"]},
        challenges=["recent note"],
        is_done_review=True,
    )
    assert done_msgs[0]["content"] == DONE_REVIEW_SYSTEM_PROMPT
    assert done_msgs[1]["content"][0]["type"] == "image_url"
    assert "Saved window state" not in done_msgs[1]["content"][1]["text"]
    assert "recent note" in done_msgs[1]["content"][1]["text"]


def test_done_rejections_hard_cap_of_one_even_after_compaction():
    from cecli.helpers.computer_use.goal_loop import GoalLoop
    from cecli.helpers.computer_use.types import GoalRequest

    calls = 0

    class FakePlanner:
        critic_fn = object()
        _compaction_count = 0

        def review_done(self, state, *, grader_verified=None, proposed_summary=""):
            nonlocal calls
            calls += 1
            return CriticFeedback(status="caution", caution="Second item missing", done=False)

    loop = object.__new__(GoalLoop)
    loop.planner = FakePlanner()
    loop._finish_planner_stream = lambda: None
    loop._done_rejections = 0
    req = GoalRequest(goal="Complete task", success_criteria="Both items visible", max_steps=10)
    frame = ScreenFrame(frame_id="f1", width=10, height=10, png=b"")

    res1, _ = loop._execute_done(
        1, "done", {"type": "done", "summary": "try 1"}, frame, req, stop_check=lambda: None
    )
    assert res1.status == "rejected"
    assert calls == 1

    res2, _ = loop._execute_done(
        2, "done", {"type": "done", "summary": "try 2"}, frame, req, stop_check=lambda: None
    )
    assert res2.status == "done"
    assert calls == 1

    loop.planner._compaction_count = 1
    res3, _ = loop._execute_done(
        3, "done", {"type": "done", "summary": "try 3"}, frame, req, stop_check=lambda: None
    )
    assert res3.status == "done"
    assert calls == 1
