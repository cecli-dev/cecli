"""On-device voice recording and transcription.

Records microphone audio (via ``sounddevice``) and transcribes it locally using
Moonshine's on-device models instead of sending the audio to OpenAI's Whisper
API. The model is downloaded and cached on first use. When an ``on_text``
callback is supplied the transcriber streams partial transcripts back as the
model generates them, so callers can feed the user's input in chunks.
"""

import asyncio
import os
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor

_WSLG_PULSE_SOCKET = "/mnt/wslg/PulseServer"

# Below this RMS level a recording is treated as silent (no usable mic input).
_SILENCE_RMS_THRESHOLD = 0.005

_DEFAULT_SILENCE_MS = 800
_DEFAULT_MIN_SPEECH_MS = 300
_DEFAULT_SPEECH_RMS = _SILENCE_RMS_THRESHOLD
_DEFAULT_NOISE_FLOOR_FACTOR = 3.0
_NOISE_FLOOR_ALPHA = 0.05

# Moonshine voice-asset language tags (ISO639-1) whose models are shipped.
_MOONSHINE_LANGUAGES = ("ar", "es", "de", "en", "ja", "ko", "vi", "uk", "zh", "tl")

# Human-readable language names -> Moonshine tags. These cover the values that
# ``coder.get_user_language()`` returns (via ``normalize_language``).
_LANGUAGE_NAME_TO_CODE = {
    "english": "en",
    "spanish": "es",
    "german": "de",
    "arabic": "ar",
    "japanese": "ja",
    "korean": "ko",
    "vietnamese": "vi",
    "ukrainian": "uk",
    "chinese": "zh",
    "mandarin": "zh",
    "tagalog": "tl",
}

# Languages whose tokenizer does not use the Latin alphabet require a higher
# hallucination-detection threshold in Moonshine's transcriber.
_NON_LATIN_LANGUAGES = frozenset(("ar", "ja", "zh", "ko", "uk"))

# Languages that ship a streaming model. Korean and Ukrainian do not yet, so
# those fall back to the buffered (non-streaming) path even with ``on_text``.
_STREAMING_LANGUAGES = frozenset(("ar", "de", "es", "en", "ja", "tl", "vi", "zh"))

# Sentinel placed on the cross-process text queue once streaming is finished.
_STREAM_END = "\0__MOONSHINE_STREAM_END__"

# Hugging Face mirror for Moonshine's native ONNX runtime models.
_HF_REPO_ID = "moonshine-ai/moonshine-voice-assets"
_HF_MODELS = {
    "en": {
        "path": "model/small-streaming-en/quantized_26_08_21",
        "files": (
            "adapter.ort",
            "cross_kv.ort",
            "decoder_kv.ort",
            "encoder.ort",
            "frontend.model.ort",
            "frontend.weights.ort",
            "streaming_config.json",
            "tokenizer.bin",
        ),
    },
}


class SoundDeviceError(Exception):
    """Raised when the audio recording stack cannot be initialized."""


class VoiceResult(str):
    """Transcript string carrying whether VAD auto-submit ended the recording."""

    def __new__(cls, text="", auto_submitted=False):
        result = super().__new__(cls, text or "")
        result.text = str.__str__(result)
        result.auto_submitted = bool(auto_submitted)
        return result

    def __reduce__(self):
        return (self.__class__, (str(self), self.auto_submitted))


def resolve_moonshine_language(voice_language=None, user_language=None):
    """Resolve the Moonshine model language from a voice-language setting.

    Precedence is an explicit ``voice_language`` value, then the detected
    user/chat language, finally ``en``. Each input may be an ISO639-1 code or a
    human-readable language name (e.g. ``English``).
    """
    code = _normalize_moonshine_language(voice_language)

    if code:
        return code

    code = _normalize_moonshine_language(user_language)

    if code:
        return code

    return "en"


class Voice:
    """Record microphone audio and transcribe it on-device with Moonshine."""

    def __init__(self, audio_format="wav", device_name=None):
        missing = [name for name in ("sounddevice", "soundfile") if not _module_available(name)]
        if missing:
            raise SoundDeviceError(f"missing Python package(s): {', '.join(missing)}")

        # PortAudio must not be loaded in the parent: forking with an
        # initialized ALSA/Pulse context corrupts it in the worker
        # (paBadIODeviceCombination). The worker imports it after the fork.
        self.audio_format = audio_format
        self.device_name = device_name
        self._executor = ProcessPoolExecutor(max_workers=1)

    async def record_and_transcribe(
        self,
        history=None,
        language=None,
        on_text=None,
        on_status=None,
        stop_binding=None,
        stop_queue=None,
        auto_submit=False,
        silence_ms=_DEFAULT_SILENCE_MS,
        min_speech_ms=_DEFAULT_MIN_SPEECH_MS,
        speech_rms=_DEFAULT_SPEECH_RMS,
        noise_floor_factor=_DEFAULT_NOISE_FLOOR_FACTOR,
    ):
        """Record until Enter, stop input, or a detected speech endpoint.

        ``stop_queue`` is a caller-owned, thread-safe ``queue.Queue``. Queue
        mode never accesses stdin. Cancellation signals the worker in queue
        mode and waits for it to finish before releasing IPC resources. In
        CLI mode the worker still needs Enter before cancellation can finish.
        With ``auto_submit`` enabled the worker stops on trailing silence and
        returns a ``VoiceResult`` carrying whether the endpoint triggered.
        """
        import multiprocessing

        loop = asyncio.get_running_loop()
        stdin_fd = sys.stdin.fileno() if stop_queue is None else None
        manager = None
        text_queue = None
        status_queue = None
        worker_stop_queue = None
        stop_task = None
        drain_tasks = []

        try:
            if on_text is not None or on_status is not None or stop_queue is not None:
                manager = multiprocessing.Manager()

            if on_text is not None:
                text_queue = manager.Queue()
                drain_tasks.append(loop.create_task(_drain_text_queue(text_queue, on_text)))

            if on_status is not None:
                status_queue = manager.Queue()
                drain_tasks.append(loop.create_task(_drain_status_queue(status_queue, on_status)))

            if stop_queue is not None:
                worker_stop_queue = manager.Queue()
                stop_task = loop.create_task(_bridge_stop_queue(stop_queue, worker_stop_queue))

            worker_args = [
                stdin_fd,
                self.audio_format,
                self.device_name,
                history,
                language,
                text_queue,
                status_queue,
                stop_binding,
                worker_stop_queue,
            ]

            if (
                auto_submit
                or silence_ms != _DEFAULT_SILENCE_MS
                or min_speech_ms != _DEFAULT_MIN_SPEECH_MS
                or speech_rms != _DEFAULT_SPEECH_RMS
                or noise_floor_factor != _DEFAULT_NOISE_FLOOR_FACTOR
            ):
                worker_args.extend(
                    [auto_submit, silence_ms, min_speech_ms, speech_rms, noise_floor_factor]
                )

            worker_future = loop.run_in_executor(
                self._executor,
                _run_record_process,
                *worker_args,
            )

            try:
                return await asyncio.shield(worker_future)
            except asyncio.CancelledError:
                if worker_stop_queue is not None:
                    worker_stop_queue.put(None)

                while not worker_future.done():
                    try:
                        await asyncio.shield(worker_future)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break

                if not worker_future.cancelled():
                    worker_future.exception()

                raise

        finally:
            if stop_task is not None:
                stop_task.cancel()
                await asyncio.gather(stop_task, return_exceptions=True)

            for drain_task in drain_tasks:
                try:
                    await asyncio.wait_for(drain_task, timeout=5)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    drain_task.cancel()

            if manager is not None:
                manager.shutdown()

    def close(self):
        """Shut down the owned executor after recording has finished.

        This synchronous method waits for worker processes to exit. Stop and
        await any active recording before calling it; a Voice cannot be used
        again after it is closed.
        """
        self._executor.shutdown(wait=True)


def _run_record_process(
    stdin_fd,
    audio_format,
    device_name,
    history,
    language,
    text_queue=None,
    status_queue=None,
    stop_binding=None,
    stop_queue=None,
    auto_submit=False,
    silence_ms=_DEFAULT_SILENCE_MS,
    min_speech_ms=_DEFAULT_MIN_SPEECH_MS,
    speech_rms=_DEFAULT_SPEECH_RMS,
    noise_floor_factor=_DEFAULT_NOISE_FLOOR_FACTOR,
):
    """Record mic audio and transcribe it on-device with Moonshine.

    Runs in a worker process so blocking mic/recording and model inference do
    not stall the asyncio event loop. When ``text_queue`` is provided and the
    language has a streaming model the audio is streamed into a Moonshine
    ``Transcriber`` and intermediate transcripts are pushed onto the queue as
    they are produced. The ``history`` context the
    cloud API accepted is not applied; Moonshine transcription runs on-device.
    """
    import queue
    import threading

    _configure_pulse_server()

    import sounddevice as sd
    import soundfile as sf

    if stop_queue is None:
        # Only the CLI worker owns terminal input.
        sys.stdin = os.fdopen(os.dup(stdin_fd))

    q = queue.Queue()
    endpoint_event = threading.Event() if auto_submit else None
    detector = None

    def callback(indata, frames, time, status):
        q.put(indata.copy())

        if detector is not None and detector.process_block(indata, sample_rate):
            endpoint_event.set()

    try:
        # Device setup.
        device_id = None

        if device_name:
            for i, d in enumerate(sd.query_devices()):
                if device_name in d["name"]:
                    device_id = i
                    break

        info = sd.query_devices(device_id, "input")
        sample_rate = int(info["default_samplerate"])

        if auto_submit:
            detector = _EndpointDetector(
                silence_ms=silence_ms,
                min_speech_ms=min_speech_ms,
                speech_rms=speech_rms,
                noise_floor_factor=noise_floor_factor,
            )

        if text_queue is not None and language in _STREAMING_LANGUAGES:
            text = _record_and_stream(
                q,
                callback,
                sample_rate,
                device_id,
                language,
                text_queue,
                status_queue,
                stop_binding,
                stop_queue,
                endpoint_event=endpoint_event,
            )
            return _make_voice_result(
                text,
                auto_submit,
                auto_submitted=bool(endpoint_event and endpoint_event.is_set()),
            )

        # Buffered path: record into a temp WAV, then transcribe the whole clip.
        with tempfile.NamedTemporaryFile(suffix=f".{audio_format}", delete=False) as tmp_file:
            temp_path = tmp_file.name

        try:
            stream = _open_input_stream(callback, sample_rate, device_id)
            with stream:
                _status(status_queue, f"\n⬤ recording: {stop_binding or 'Enter'} to stop")
                _wait_for_stop(stop_queue, endpoint_event)

            # Write buffered audio using the named path.
            total_energy = 0.0
            total_samples = 0

            with sf.SoundFile(
                temp_path, mode="w", samplerate=sample_rate, channels=1, format="WAV"
            ) as file:
                while not q.empty():
                    block = q.get()
                    file.write(block)
                    total_energy += float((block * block).sum())
                    total_samples += block.size

            if total_samples and (total_energy / total_samples) ** 0.5 < _SILENCE_RMS_THRESHOLD:
                _status(
                    status_queue,
                    "\nNo audio detected on the input device - check that your microphone is "
                    "selected, unmuted, and reachable from this session.",
                )

            # On-device transcription.
            _status(status_queue, "\n⬤ Transcribing")
            text = _transcribe_local(temp_path, language, status_queue)
            return _make_voice_result(
                text,
                auto_submit,
                auto_submitted=bool(endpoint_event and endpoint_event.is_set()),
            )
        finally:
            # Manual cleanup since delete=False was used.
            if os.path.exists(temp_path):
                os.remove(temp_path)
    finally:
        if text_queue is not None:
            text_queue.put(_STREAM_END)

        if status_queue is not None:
            status_queue.put(_STREAM_END)


def _record_and_stream(
    q,
    callback,
    sample_rate,
    device_id,
    language,
    text_queue,
    status_queue=None,
    stop_binding=None,
    stop_queue=None,
    endpoint_event=None,
):
    """Stream microphone audio and return the assembled transcript.

    A feeder thread keeps the sounddevice callback non-blocking. Partial text
    is pushed cumulatively; the feeder is joined before the transcriber is
    closed, including on recording errors. Any stop queue item ends recording;
    without a queue, Enter ends recording as in the CLI buffered path.
    """
    import threading

    from moonshine_voice.transcriber import LineCompleted, LineStarted, LineTextChanged

    transcriber = _build_transcriber(language, status_queue)
    completed_lines = []
    current_line = ""
    last_pushed = ""
    total_energy = 0.0
    total_samples = 0

    def _push_cumulative():
        nonlocal last_pushed

        parts = [part.strip() for part in completed_lines if part and part.strip()]
        current = current_line.strip()

        if current:
            parts.append(current)

        if parts:
            joined = " ".join(parts)

            if joined != last_pushed:
                text_queue.put(joined)
                last_pushed = joined

    def on_event(event):
        nonlocal current_line

        if event is None or event.line is None:
            return

        if isinstance(event, LineStarted):
            current_line = ""
            _push_cumulative()
        elif isinstance(event, LineTextChanged):
            current_line = event.line.text or ""
            _push_cumulative()
        elif isinstance(event, LineCompleted):
            text = (event.line.text or "").strip()

            if text:
                completed_lines.append(text)

            current_line = ""
            _push_cumulative()

    def feed():
        nonlocal total_energy, total_samples

        while True:
            block = q.get()

            if block is None:
                break

            data = block.reshape(-1).tolist()
            transcriber.add_audio(data, sample_rate)
            total_energy += float((block * block).sum())
            total_samples += block.size

    try:
        transcriber.add_listener(on_event)
        transcriber.start()
        feed_thread = threading.Thread(target=feed, daemon=True)
        feed_thread.start()

        try:
            stream = _open_input_stream(callback, sample_rate, device_id)
            with stream:
                _status(status_queue, f"\n⬤ recording: {stop_binding or 'Enter'} to stop")
                _wait_for_stop(stop_queue, endpoint_event)
        finally:
            q.put(None)
            feed_thread.join()

        if total_samples and (total_energy / total_samples) ** 0.5 < _SILENCE_RMS_THRESHOLD:
            _status(
                status_queue,
                "\nNo audio detected on the input device - check that your microphone is "
                "selected, unmuted, and reachable from this session.",
            )

        transcript = transcriber.stop()
        # Some streaming models return an empty transcript once the lines were
        # delivered to the listener, so keep the last streamed text as a fallback.
        return _join_transcript(transcript) or last_pushed or None
    finally:
        transcriber.close()


def _transcribe_local(wav_path, language="en", status_queue=None):
    """Transcribe a mono WAV on-device using Moonshine.

    Downloads and caches the model via ``moonshine_voice`` on first use. The
    ``language`` is a Moonshine tag (``en``, ``es``, ``zh``, ...).
    """
    from moonshine_voice.utils import load_wav_file

    audio_data, sample_rate = load_wav_file(wav_path)
    transcriber = _build_transcriber(language, status_queue)

    try:
        transcript = transcriber.transcribe_without_streaming(audio_data, sample_rate=sample_rate)
    finally:
        transcriber.close()

    return _join_transcript(transcript)


def _build_transcriber(language, status_queue=None):
    from moonshine_voice import Transcriber

    language = language or "en"
    model_arch = _model_arch_for_language(language)
    model_root = _model_root_for_language(language, model_arch, status_queue)

    options = None

    if language in _NON_LATIN_LANGUAGES:
        options = {"max_tokens_per_second": 13.0}

    # ONNX Runtime probes GPU devices when it creates a session and warns on
    # stderr when none exists (WSL), then falls back to CPU silently.
    with _silence_native_stderr():
        return Transcriber(
            model_path=model_root,
            model_arch=model_arch,
            options=options,
        )


def _model_root_for_language(language, model_arch, status_queue=None):
    """Return the local model root, preferring the Hugging Face mirror.

    ``en`` is fetched from Hugging Face so corporate networks that block
    Moonshine's CDN can still download it, falling back to Moonshine's CDN-backed
    loader when the mirror is unreachable. Other languages use the CDN loader.
    """
    from moonshine_voice import get_model_for_language

    if language in _HF_MODELS:
        try:
            return _download_model_from_hf(language, status_queue)
        except Exception:
            # The Hugging Face mirror is unreachable; fall back to the CDN.
            pass

    root, _ = get_model_for_language(
        language,
        model_arch,
        on_progress=_download_progress(status_queue),
    )

    return root


def _model_arch_for_language(language):
    from moonshine_voice import ModelArch

    if language == "en":
        return ModelArch.SMALL_STREAMING

    return None


def _normalize_moonshine_language(value):
    if not value:
        return None

    normalized = value.strip().lower()

    if normalized in _MOONSHINE_LANGUAGES:
        return normalized

    # Strip a locale/script variant, e.g. ``zh-CN`` -> ``zh`` or ``en_US`` -> ``en``.
    primary = normalized.replace("-", "_").split("_")[0]

    if primary in _MOONSHINE_LANGUAGES:
        return primary

    return _LANGUAGE_NAME_TO_CODE.get(normalized)


def _join_transcript(transcript):
    lines = [line.text.strip() for line in transcript.lines if line.text and line.text.strip()]

    return " ".join(lines) if lines else None


async def _drain_text_queue(text_queue, on_text):
    """Forward partial transcripts from the worker to ``on_text``.

    Runs as an asyncio task so the blocking ``text_queue.get`` calls are
    marshalled onto a worker thread without stalling the event loop.
    """
    loop = asyncio.get_running_loop()

    while True:
        item = await loop.run_in_executor(None, text_queue.get)

        if item == _STREAM_END:
            break

        try:
            on_text(item)
        except Exception:
            pass


async def _drain_status_queue(status_queue, on_status):
    """Forward status messages from the worker to ``on_status``."""
    loop = asyncio.get_running_loop()

    while True:
        item = await loop.run_in_executor(None, status_queue.get)

        if item == _STREAM_END:
            break

        try:
            on_status(item)
        except Exception:
            pass


def _status(status_queue, message):
    """Report a status message to the caller, or ``print`` it when no queue is used."""
    if status_queue is not None:
        status_queue.put(message)
    else:
        print(message)


def _open_input_stream(callback, sample_rate, device_id=None):
    """Open and start an input stream, retrying devices that fail to start.

    PortAudio can transiently time out (``paTimedOut``) when starting a stream,
    as happens with WSL and PipeWire's ``pulse`` device. Each candidate is
    started eagerly so a start failure is caught and the next compatible device
    or sample rate is tried instead of aborting the recording. Returns a started
    ``sounddevice.InputStream`` for callers to use as a context manager; raises
    ``SoundDeviceError`` when nothing starts.
    """
    import sounddevice as sd

    last_error = None

    for dev, rate in _input_device_candidates(sample_rate, device_id):
        stream = None

        try:
            # Only the start attempt is muted: PortAudio writes retry chatter from C
            # when the device, not the caller, is at fault.
            with _silence_native_stderr():
                stream = sd.InputStream(samplerate=rate, channels=1, callback=callback, device=dev)
                stream.start()
        except Exception as exc:
            last_error = exc

            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

            continue

        return stream

    raise SoundDeviceError(_input_device_error_message(last_error))


def _input_device_candidates(sample_rate, device_id=None):
    """Yield ``(device, sample_rate)`` candidates for the input stream, best first."""
    import sounddevice as sd

    for rate in _sample_rates(sample_rate):
        yield (device_id, rate)

    try:
        devices = sd.query_devices()
    except Exception:
        return

    if not isinstance(devices, list):
        return

    inputs = [
        (dev, entry)
        for dev, entry in enumerate(devices)
        if isinstance(entry, dict) and entry.get("max_input_channels", 0) > 0 and dev != device_id
    ]

    if os.path.exists(_WSLG_PULSE_SOCKET):
        inputs.sort(key=lambda item: 0 if "pulse" in str(item[1].get("name", "")).lower() else 1)

    for dev, entry in inputs:
        for rate in _sample_rates(entry.get("default_samplerate") or sample_rate):
            yield (dev, rate)


def _sample_rates(sample_rate):
    """Return the sample rates to try for a device, most-preferred first."""
    rates = []

    for rate in (sample_rate, 44100, 48000, 16000):
        if rate and rate not in rates:
            rates.append(rate)

    return rates


def _input_device_error_message(err):
    """Return an actionable message when no input device can be started."""
    reason = f" ({err})" if err else ""

    return (
        "No microphone input device could be started"
        + reason
        + ". Check that your mic is the default input device (Windows: Settings > "
        "System > Sound > Input) and that Windows grants WSLg microphone access "
        "(Settings > Privacy & security > Microphone). In WSL, confirm the mic is "
        "bridged first, e.g. `PULSE_SERVER=unix:/mnt/wslg/PulseServer "
        "parec -d RDPSource --channels=1`."
    )


def _download_model_from_hf(language, status_queue=None):
    """Download the native Moonshine model for ``language`` from Hugging Face.

    Fetches the exact file set the native ``Transcriber`` expects (mirrored in
    Moonshine's Hugging Face repo) into the Moonshine cache, so a network
    that blocks ``download.moonshine.ai`` can still load ``en``. Returns
    the local model root directory.
    """
    from pathlib import Path

    import requests
    from moonshine_voice.download_file import get_cache_dir

    info = _HF_MODELS[language]
    cache_dir = Path(get_cache_dir())

    # Reuse a model already cached via Moonshine's CDN loader so users on
    # networks where both endpoints are reachable do not re-download it from
    # Hugging Face. The CDN cache mirrors the same ``path`` layout.
    cdn_root = cache_dir / "download.moonshine.ai" / info["path"]

    if all((cdn_root / name).exists() for name in info["files"]):
        return str(cdn_root)

    model_root = cache_dir / "huggingface" / info["path"]
    model_root.mkdir(parents=True, exist_ok=True)

    names = [name for name in info["files"] if not (model_root / name).exists()]

    if names:
        _status(status_queue, "Downloading the Moonshine model from Hugging Face...")

    for name in info["files"]:
        dest = model_root / name

        if dest.exists():
            continue

        url = f"https://huggingface.co/{_HF_REPO_ID}/resolve/main/{info['path']}/{name}"

        with requests.get(url, stream=True, timeout=(10, 300)) as response:
            response.raise_for_status()
            tmp = dest.with_suffix(dest.suffix + ".partial")

            with open(tmp, "wb") as file:
                for chunk in response.iter_content(chunk_size=1 << 20):
                    if chunk:
                        file.write(chunk)

        os.replace(tmp, dest)

    return str(model_root)


def _download_progress(status_queue=None):
    """Return a progress callback that silences Moonshine's tqdm download bar.

    It also reports a one-time status notice on the first download tick so
    users know the model is being fetched. When the model is already cached
    the callback is never invoked, so no misleading notice is shown.
    """
    reported = False

    def on_progress(fraction, file):
        nonlocal reported

        if not reported:
            reported = True
            _status(status_queue, "Downloading the Moonshine model...")

    return on_progress


class _EndpointDetector:
    """Conservative energy-based endpoint detector for auto-submit recording."""

    def __init__(
        self,
        silence_ms=_DEFAULT_SILENCE_MS,
        min_speech_ms=_DEFAULT_MIN_SPEECH_MS,
        speech_rms=_DEFAULT_SPEECH_RMS,
        noise_floor_factor=_DEFAULT_NOISE_FLOOR_FACTOR,
    ):
        self.silence_ms = float(silence_ms)
        self.min_speech_ms = float(min_speech_ms)
        self.speech_rms = float(speech_rms)
        self.noise_floor_factor = float(noise_floor_factor)
        self.noise_floor = 0.0
        self.speech_ms = 0.0
        self.trailing_silence_ms = 0.0
        self.speech_started = False
        self.triggered = False

    @property
    def threshold(self):
        """Return the RMS threshold for voiced audio."""
        return max(self.speech_rms, self.noise_floor * self.noise_floor_factor)

    def process_block(self, block, sample_rate):
        """Process one audio block and return True once an endpoint is detected."""
        rms, frames = _block_rms(block)
        duration_ms = frames * 1000.0 / sample_rate if sample_rate else 0.0
        return self.process_level(rms, duration_ms)

    def process_level(self, rms, duration_ms):
        """Update detector state from a block RMS level and duration."""
        if self.triggered:
            return True

        threshold = self.threshold

        if not self.speech_started:
            if rms >= threshold:
                self.speech_ms += duration_ms

                if self.speech_ms >= self.min_speech_ms:
                    self.speech_started = True
                    self.trailing_silence_ms = 0.0
            else:
                self.speech_ms = 0.0
                self._update_noise_floor(rms)

            return False

        if rms >= threshold:
            self.trailing_silence_ms = 0.0
        else:
            self.trailing_silence_ms += duration_ms

            if self.trailing_silence_ms >= self.silence_ms:
                self.triggered = True
                return True

        return False

    def _update_noise_floor(self, rms):
        self.noise_floor = (1.0 - _NOISE_FLOOR_ALPHA) * self.noise_floor + _NOISE_FLOOR_ALPHA * rms


def _block_rms(block):
    """Return ``(rms, frame_count)`` for an audio block."""
    import numpy as np

    array = np.asarray(block, dtype=np.float32)

    if array.size == 0:
        return 0.0, 0

    frames = array.shape[0] if array.ndim > 1 else array.size
    return float(np.sqrt(np.mean(array * array))), int(frames)


def _make_voice_result(text, auto_submit=False, auto_submitted=False):
    if not auto_submit or text is None:
        return text

    return VoiceResult(text, auto_submitted=auto_submitted)


def _wait_for_stop(stop_queue, endpoint_event=None):
    """Wait for any queue item, Enter in CLI mode, or a detected endpoint."""
    import queue
    import threading

    if endpoint_event is None:
        if stop_queue is not None:
            stop_queue.get()
        else:
            sys.stdin.readline()

        return

    if stop_queue is not None:
        while not endpoint_event.is_set():
            try:
                stop_queue.get(timeout=0.05)
                return
            except queue.Empty:
                continue

        return

    done = threading.Event()

    def read_stdin():
        sys.stdin.readline()
        done.set()

    threading.Thread(target=read_stdin, daemon=True).start()

    while not endpoint_event.is_set() and not done.is_set():
        done.wait(0.05)


async def _bridge_stop_queue(stop_queue, worker_stop_queue):
    """Poll caller-owned input without tying up an executor thread.

    Only arrival matters, so forward a fixed token rather than requiring the
    caller's payload to be picklable.
    """
    import queue

    while True:
        try:
            stop_queue.get_nowait()
        except queue.Empty:
            await asyncio.sleep(0.05)
        else:
            worker_stop_queue.put(None)
            return


def _module_available(name):
    """Return whether ``name`` can be imported, without importing it."""
    import importlib.util

    if name in sys.modules:
        return True

    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _configure_pulse_server():
    """Use WSLg's Pulse socket when the shell has not configured one."""
    if os.name != "posix" or os.environ.get("PULSE_SERVER"):
        return

    if os.path.exists(_WSLG_PULSE_SOCKET):
        os.environ["PULSE_SERVER"] = f"unix:{_WSLG_PULSE_SOCKET}"


def _silence_native_stderr():
    """Redirect native stderr to ``/dev/null`` for noisy C-library calls.

    PortAudio prints device retry chatter and ONNX Runtime warns about missing
    GPUs at the C level, where Python logging cannot filter it. Callers only
    wrap the specific native call; Python-level errors still surface normally.
    """
    import contextlib

    @contextlib.contextmanager
    def silenced():
        if os.name != "posix":
            yield
            return
        saved = os.dup(2)
        devnull = os.open(os.devnull, os.O_WRONLY)

        try:
            os.dup2(devnull, 2)
            yield
        finally:
            os.dup2(saved, 2)
            os.close(devnull)
            os.close(saved)

    return silenced()
