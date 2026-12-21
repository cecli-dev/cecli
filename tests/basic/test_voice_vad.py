import asyncio
import contextlib
import queue
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import numpy as np
import pytest

from cecli.commands.voice import VoiceCommand
from cecli.voice import Voice, VoiceResult, _EndpointDetector, _run_record_process


@pytest.mark.asyncio
async def test_voice_auto_submit_forwards_worker_args_only_when_enabled():
    with (
        patch.dict("sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}),
        patch("cecli.voice.ProcessPoolExecutor"),
    ):
        voice = Voice()

    loop = asyncio.get_running_loop()
    future = loop.create_future()
    future.set_result("text")

    with (
        patch.object(loop, "run_in_executor", return_value=future) as submit,
        patch("sys.stdin.fileno", return_value=42),
    ):
        result = await voice.record_and_transcribe(
            auto_submit=True,
            silence_ms=500,
            min_speech_ms=100,
            speech_rms=0.02,
            noise_floor_factor=4.0,
        )

    assert result == "text"
    args = submit.call_args.args
    assert args[11:] == (True, 500, 100, 0.02, 4.0)

    future = loop.create_future()
    future.set_result("manual")

    with (
        patch.object(loop, "run_in_executor", return_value=future) as submit,
        patch("sys.stdin.fileno", return_value=42),
    ):
        result = await voice.record_and_transcribe()

    assert result == "manual"
    assert len(submit.call_args.args) == 11


def test_endpoint_detector_requires_speech_and_trailing_silence():
    detector = _EndpointDetector(silence_ms=200, min_speech_ms=300, speech_rms=0.01)
    voiced = np.full(1600, 0.05, dtype=np.float32)
    silent = np.zeros(1600, dtype=np.float32)

    assert detector.process_block(voiced, 16000) is False
    assert detector.process_block(voiced, 16000) is False
    assert detector.speech_started is False
    assert detector.process_block(voiced, 16000) is False
    assert detector.speech_started is True

    assert detector.process_block(silent, 16000) is False
    assert detector.process_block(silent, 16000) is True
    assert detector.triggered is True


@pytest.mark.asyncio
async def test_voice_command_tui_auto_submit_returns_result():
    io = MagicMock(placeholder="draft")
    tui = MagicMock()
    tui.get_keys_for.return_value = "ctrl+r"
    coder = SimpleNamespace(
        tui=MagicMock(return_value=tui),
        agent_config={"voice_auto_submit": True},
        voice_language=None,
        voice_format=None,
        voice_input_device=None,
        get_user_language=MagicMock(return_value="English"),
    )
    recorder = MagicMock()
    recorder.record_and_transcribe = AsyncMock(
        return_value=VoiceResult("he said hi", auto_submitted=True)
    )

    result = await VoiceCommand.execute(
        io, coder, "", voice_instance=recorder, stop_queue=queue.Queue()
    )

    assert isinstance(result, VoiceResult)
    assert result == "he said hi"
    assert result.auto_submitted is True
    assert recorder.record_and_transcribe.await_args.kwargs["auto_submit"] is True
    assert tui.set_input_value.call_args_list[-1] == call("he said hi")


@pytest.mark.asyncio
@pytest.mark.parametrize("has_run", [False, True])
async def test_voice_command_cli_auto_submit_uses_coder_run_or_placeholder(has_run):
    io = MagicMock(placeholder="draft")
    coder = SimpleNamespace(
        tui=None,
        agent_config={"voice_auto_submit": True},
        voice_language=None,
        voice_format=None,
        voice_input_device=None,
        get_user_language=MagicMock(return_value="English"),
    )

    if has_run:
        coder.run = AsyncMock()

    recorder = MagicMock()
    recorder.record_and_transcribe = AsyncMock(
        return_value=VoiceResult("final transcript", auto_submitted=True)
    )

    await VoiceCommand.execute(io, coder, "", voice_instance=recorder)

    if has_run:
        coder.run.assert_awaited_once_with("final transcript")
        assert io.placeholder is None
    else:
        assert io.placeholder == "final transcript"


@pytest.mark.asyncio
async def test_voice_command_cli_manual_result_does_not_submit():
    io = MagicMock(placeholder="draft")
    coder = SimpleNamespace(
        tui=None,
        agent_config={"voice_auto_submit": True},
        voice_language=None,
        voice_format=None,
        voice_input_device=None,
        get_user_language=MagicMock(return_value="English"),
        run=AsyncMock(),
    )
    recorder = MagicMock()
    recorder.record_and_transcribe = AsyncMock(
        return_value=VoiceResult("manual transcript", auto_submitted=False)
    )

    await VoiceCommand.execute(io, coder, "", voice_instance=recorder)

    coder.run.assert_not_awaited()
    assert io.placeholder == "manual transcript"


@pytest.mark.asyncio
async def test_tui_run_voice_injects_auto_submitted_text():
    from cecli.tui.app import TUI
    from cecli.tui.widgets.input_area import InputArea

    fake_app = SimpleNamespace(
        set_voice_hint=MagicMock(),
        show_error=MagicMock(),
        update_key_hints=MagicMock(),
        on_input_area_submit=MagicMock(),
        _voice_stop_queue=object(),
        _voice_stopping=True,
        _currently_generating=False,
    )
    coder = MagicMock(io=MagicMock())

    with patch(
        "cecli.commands.voice.VoiceCommand.execute",
        new=AsyncMock(return_value=VoiceResult("spoken command", auto_submitted=True)),
    ):
        await TUI._run_voice(fake_app, coder, queue.Queue())

    fake_app.on_input_area_submit.assert_called_once()
    message = fake_app.on_input_area_submit.call_args.args[0]
    assert isinstance(message, InputArea.Submit)
    assert message.value == "spoken command"
    assert fake_app._voice_stop_queue is None


@pytest.mark.asyncio
async def test_tui_run_voice_manual_result_keeps_composer():
    from cecli.tui.app import TUI

    fake_app = SimpleNamespace(
        set_voice_hint=MagicMock(),
        show_error=MagicMock(),
        update_key_hints=MagicMock(),
        on_input_area_submit=MagicMock(),
        _voice_stop_queue=object(),
        _voice_stopping=True,
        _currently_generating=False,
    )

    with patch(
        "cecli.commands.voice.VoiceCommand.execute",
        new=AsyncMock(return_value=""),
    ):
        await TUI._run_voice(fake_app, MagicMock(io=MagicMock()), queue.Queue())

    fake_app.on_input_area_submit.assert_not_called()


@pytest.mark.asyncio
async def test_tui_run_voice_continuous_re_enables_after_auto_submit_until_stopped():
    from cecli.tui.app import TUI
    from cecli.tui.widgets.input_area import InputArea

    fake_app = SimpleNamespace(
        set_voice_hint=MagicMock(),
        show_error=MagicMock(),
        update_key_hints=MagicMock(),
        on_input_area_submit=MagicMock(),
        _voice_stop_queue=object(),
        _voice_stopping=False,
        _currently_generating=False,
    )
    coder = MagicMock(io=MagicMock())
    outcomes = [
        VoiceResult("first spoken command", auto_submitted=True),
        VoiceResult("second spoken command", auto_submitted=True),
        VoiceResult("manual stop draft", auto_submitted=False),
    ]

    async def fake_execute(_io, _coder, _args, **_kwargs):
        return outcomes.pop(0)

    with patch("cecli.commands.voice.VoiceCommand.execute", side_effect=fake_execute) as execute:
        await TUI._run_voice(fake_app, coder, queue.Queue())

    assert execute.call_count == 3
    submitted = [call_args.args[0] for call_args in fake_app.on_input_area_submit.call_args_list]
    assert [msg.value for msg in submitted] == ["first spoken command", "second spoken command"]
    assert all(isinstance(msg, InputArea.Submit) for msg in submitted)
    assert fake_app._voice_stop_queue is None
    assert fake_app._voice_stopping is False


@pytest.mark.asyncio
async def test_tui_run_voice_auto_submit_interrupts_active_generation():
    from cecli.tui.app import TUI
    from cecli.tui.widgets.input_area import InputArea

    active_task = asyncio.create_task(asyncio.sleep(10))
    coder = SimpleNamespace(io=SimpleNamespace(output_task=active_task))

    def finish_task():
        active_task.cancel()

    worker = SimpleNamespace(coder=coder, interrupt=MagicMock(side_effect=finish_task))
    fake_app = SimpleNamespace(
        set_voice_hint=MagicMock(),
        show_error=MagicMock(),
        update_key_hints=MagicMock(),
        on_input_area_submit=MagicMock(),
        worker=worker,
        _voice_stop_queue=object(),
        _voice_stopping=True,
        _voice_hint_text=None,
        _currently_generating=True,
    )
    fake_app._interrupt_active_generation_for_voice = (
        lambda c: TUI._interrupt_active_generation_for_voice(fake_app, c)
    )

    with (
        patch(
            "cecli.commands.voice.VoiceCommand.execute",
            new=AsyncMock(return_value=VoiceResult("stop and open firefox", auto_submitted=True)),
        ),
        patch("cecli.tui.app.AgentService.get_instance", return_value=None),
    ):
        await TUI._run_voice(fake_app, coder, queue.Queue())

    worker.interrupt.assert_called_once()
    fake_app.on_input_area_submit.assert_called_once()
    msg = fake_app.on_input_area_submit.call_args.args[0]
    assert isinstance(msg, InputArea.Submit)
    assert msg.value == "stop and open firefox"


def test_tui_update_key_hints_keeps_recording_while_voice_active():
    from cecli.tui.app import TUI

    hints = MagicMock()
    fake_app = SimpleNamespace(
        _mouse_hold_timer=None,
        _currently_generating=False,
        _voice_stop_queue=object(),
        _voice_hint_text="⬤ recording",
        query_one=MagicMock(return_value=hints),
        app=SimpleNamespace(
            get_keys_for=MagicMock(side_effect=lambda k: "esc" if k == "stop" else "enter")
        ),
    )

    TUI.update_key_hints(fake_app, generating=True)
    assert fake_app._currently_generating is True
    hints.update_right.assert_called_with("⬤ recording")

    TUI.update_key_hints(fake_app, generating=False)
    assert fake_app._currently_generating is False
    hints.update_right.assert_called_with("⬤ recording")

    fake_app._voice_stop_queue = None
    fake_app._voice_hint_text = None
    TUI.update_key_hints(fake_app, generating=False)
    hints.update_right.assert_called_with("enter to submit")


@pytest.mark.asyncio
async def test_yield_wait_wakes_on_queued_message_and_interrupt():
    from cecli.helpers.threading import ThreadSafeEvent
    from cecli.tools._yield import Tool as YieldTool

    coder = SimpleNamespace(
        interrupt_event=ThreadSafeEvent(),
        _computer_goal_manager=SimpleNamespace(
            status=lambda: {"active": {"status": "running"}, "pending": []}
        ),
    )

    queued = []
    fake_manager = SimpleNamespace(_queue=queued)

    async def inject_message():
        await asyncio.sleep(0.05)
        queued.append({"role": "user", "content": "stop and do something else"})

    with patch(
        "cecli.helpers.conversation.service.ConversationService.get_manager",
        return_value=fake_manager,
    ):
        injector = asyncio.create_task(inject_message())
        response = await YieldTool.execute(coder, wait=30)
        await injector

    assert "incoming user message" in str(response.to_dict())

    queued.clear()

    async def trigger_interrupt():
        await asyncio.sleep(0.05)
        coder.interrupt_event.set()

    with patch(
        "cecli.helpers.conversation.service.ConversationService.get_manager",
        return_value=fake_manager,
    ):
        interrupter = asyncio.create_task(trigger_interrupt())
        response2 = await YieldTool.execute(coder, wait=30)
        await interrupter

    assert "Wait interrupted after" in str(response2.to_dict())


def test_worker_auto_submit_stops_on_endpoint():
    status_queue = queue.Queue()
    result, transcribe = _run_worker(
        blocks=[
            np.full(1600, 0.05, dtype=np.float32),
            np.full(1600, 0.05, dtype=np.float32),
            np.zeros(1600, dtype=np.float32),
            np.zeros(1600, dtype=np.float32),
        ],
        stop_queue=queue.Queue(),
        status_queue=status_queue,
        auto_submit=True,
        silence_ms=200,
        min_speech_ms=100,
        speech_rms=0.01,
        noise_floor_factor=3.0,
    )

    assert isinstance(result, VoiceResult)
    assert result == "final transcript"
    assert result.auto_submitted is True
    transcribe.assert_called_once()


def test_worker_manual_stop_still_returns_unsubmitted_result():
    stop_queue = queue.Queue()
    stop_queue.put(None)
    result, transcribe = _run_worker(
        blocks=[np.zeros(1600, dtype=np.float32)],
        stop_queue=stop_queue,
        status_queue=queue.Queue(),
        auto_submit=True,
    )

    assert isinstance(result, VoiceResult)
    assert result == "final transcript"
    assert result.auto_submitted is False
    transcribe.assert_called_once()


def _run_worker(
    blocks,
    stop_queue,
    status_queue,
    auto_submit=False,
    silence_ms=800,
    min_speech_ms=300,
    speech_rms=0.005,
    noise_floor_factor=3.0,
):
    sounddevice = MagicMock()
    sounddevice.query_devices.return_value = {"default_samplerate": 16000}

    class FakeStream:
        def __init__(self, callback, stream_blocks):
            self.callback = callback
            self.stream_blocks = stream_blocks

        def start(self):
            for block in self.stream_blocks:
                self.callback(block, len(block), None, None)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def close(self):
            pass

    sounddevice.InputStream.side_effect = lambda **kwargs: FakeStream(kwargs["callback"], blocks)

    with (
        patch.dict(
            "sys.modules",
            {"sounddevice": sounddevice, "soundfile": MagicMock()},
        ),
        patch("cecli.voice._silence_native_stderr", contextlib.nullcontext),
        patch("cecli.voice.tempfile.NamedTemporaryFile") as tempfile,
        patch("cecli.voice.os.path.exists", return_value=False),
        patch("cecli.voice._transcribe_local", return_value="final transcript") as transcribe,
    ):
        tempfile.return_value.__enter__.return_value.name = "unused.wav"
        result = _run_record_process(
            None,
            "wav",
            None,
            None,
            "ko",
            None,
            status_queue,
            None,
            stop_queue,
            auto_submit,
            silence_ms,
            min_speech_ms,
            speech_rms,
            noise_floor_factor,
        )

    return result, transcribe
