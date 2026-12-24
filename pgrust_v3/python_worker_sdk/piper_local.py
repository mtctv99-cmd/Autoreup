"""Piper CPU synthesis using an explicitly configured local voice per lane."""
from pathlib import Path
import wave

from .models import PermanentTaskError


def speech_tempo(duration_ms: int, window_ms: int, *, policy: str = "strict") -> float:
    if any(type(n) is not int or n <= 0 for n in (duration_ms, window_ms)):
        raise PermanentTaskError("invalid speech fit interval")
    if policy == "strict":
        if duration_ms * 5 > window_ms * 7:
            raise PermanentTaskError("synthesized speech does not fit source cue at 1.4x")
        return max(1.0, duration_ms / window_ms)
    if policy == "stretch":
        max_window = round(window_ms * 1.5)
        if duration_ms * 5 > max_window * 7:
            raise PermanentTaskError("synthesized speech does not fit source cue at 1.4x even with 1.5x stretch")
        return min(1.4, max(1.0, duration_ms / window_ms))
    if policy == "lenient":
        max_window = round(window_ms * 1.5)
        ratio = duration_ms / max_window
        if ratio > 1.65:
            raise PermanentTaskError("synthesized speech exceeds lenient 1.65x fit ceiling")
        return min(1.65, max(1.0, duration_ms / window_ms))
    raise PermanentTaskError(f"unsupported speech fit policy: {policy}")


def verify_speech_wav(path: Path) -> int:
    try:
        with wave.open(str(path), "rb") as stream:
            rate, frames = stream.getframerate(), stream.getnframes()
            if (stream.getnchannels(), stream.getsampwidth(), stream.getcomptype()) != (1, 2, "NONE") \
                    or not 8000 <= rate <= 48000 or not 1 <= frames <= 120 * rate:
                raise PermanentTaskError("invalid synthesized PCM WAV")
            signal = False
            for offset in range(0, frames, rate):
                count = min(rate, frames - offset)
                samples = stream.readframes(count)
                if len(samples) != count * 2:
                    raise PermanentTaskError("truncated synthesized WAV")
                signal = signal or any(samples)
    except (OSError, EOFError, wave.Error) as exc:
        raise PermanentTaskError("invalid synthesized WAV") from exc
    if not signal:
        raise PermanentTaskError("silent synthesized WAV")
    return max(1, (frames * 1000 + rate // 2) // rate)


class LocalPiper:
    def __init__(self, models):
        self.models = {}
        self.voices = {}
        for lane, file in models.items():
            model = Path(file).resolve(strict=True)
            config = model.with_suffix(".onnx.json")
            if model.suffix != ".onnx" or not model.is_file() or not config.is_file():
                raise ValueError("Piper requires a local ONNX model and its config")
            self.models[lane] = (model, config)

    def __call__(self, text, lane, output: Path) -> int:
        if lane not in self.models:
            raise PermanentTaskError("Piper voice not configured for this lane")
        if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > 4096:
            raise PermanentTaskError("invalid text for local synthesis")
        if lane not in self.voices:
            from piper import PiperVoice

            model, config = self.models[lane]
            self.voices[lane] = PiperVoice.load(model, config_path=config, use_cuda=False)
        # Caller supplies an attempt-private temporary path, then promotes after verification.
        with output.open("xb") as temporary, wave.open(temporary, "wb") as stream:
            self.voices[lane].synthesize_wav(text, stream)
        return verify_speech_wav(output)
