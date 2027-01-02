"""Voice activity detection and transcript result helpers for voice recording."""

from dataclasses import dataclass

# Below this RMS level a recording is treated as silent (no usable mic input).
_SILENCE_RMS_THRESHOLD = 0.005

_DEFAULT_SILENCE_MS = 800
_DEFAULT_MIN_SPEECH_MS = 300
_DEFAULT_SPEECH_RMS = _SILENCE_RMS_THRESHOLD
_DEFAULT_NOISE_FLOOR_FACTOR = 3.0
_NOISE_FLOOR_ALPHA = 0.05


@dataclass(frozen=True)
class VadOptions:
    """Endpoint-detection settings passed to the recording worker."""

    auto_submit: bool = False
    silence_ms: float = _DEFAULT_SILENCE_MS
    min_speech_ms: float = _DEFAULT_MIN_SPEECH_MS
    speech_rms: float = _DEFAULT_SPEECH_RMS
    noise_floor_factor: float = _DEFAULT_NOISE_FLOOR_FACTOR

    @property
    def uses_custom_settings(self):
        """Return whether the worker needs explicit VAD settings."""
        return (
            self.auto_submit
            or self.silence_ms != _DEFAULT_SILENCE_MS
            or self.min_speech_ms != _DEFAULT_MIN_SPEECH_MS
            or self.speech_rms != _DEFAULT_SPEECH_RMS
            or self.noise_floor_factor != _DEFAULT_NOISE_FLOOR_FACTOR
        )

    def worker_args(self):
        """Return the trailing worker arguments in positional order."""
        return (
            self.auto_submit,
            self.silence_ms,
            self.min_speech_ms,
            self.speech_rms,
            self.noise_floor_factor,
        )


class VoiceResult(str):
    """Transcript string carrying whether VAD auto-submit ended the recording."""

    def __new__(cls, text="", auto_submitted=False):
        result = super().__new__(cls, text or "")
        result.text = str.__str__(result)
        result.auto_submitted = bool(auto_submitted)
        return result

    def __reduce__(self):
        return (self.__class__, (str(self), self.auto_submitted))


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
