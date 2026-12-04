"""Vietnamese speech-to-text via PhoWhisper.

PhoWhisper (VinAI) is a Whisper checkpoint fine-tuned on Vietnamese speech; it
is used through ``transformers``' ASR pipeline, so no training happens here --
the model is downloaded once and run locally.

**Lazy loading is the point of this module's structure.** The smallest
checkpoint is still hundreds of megabytes, and the gateway must start in
seconds on a laptop with no model cached. So:

* the heavy imports happen on first transcription, not at import time,
* the gateway starts and serves the dashboard whether or not the model exists,
* ``available`` reports honestly, and the UI falls back to the text box.

That last point is a requirement, not a nicety: voice is one input path, and
the system has to stay fully usable when it is unavailable.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import tempfile
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("homepilot.stt")

TARGET_SAMPLE_RATE = 16_000
MAX_DURATION_S = 60.0


class STTError(RuntimeError):
    """Raised when audio cannot be transcribed."""


class STTUnavailable(STTError):
    """Raised when the STT backend is not installed or not loadable."""


@dataclass
class TranscriptionResult:
    text: str
    language: str
    model: str
    engine: str
    duration_s: float | None = None
    confidence: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "language": self.language,
            "model": self.model,
            "engine": self.engine,
            "duration_s": self.duration_s,
            "confidence": self.confidence,
        }


@dataclass
class PhoWhisperService:
    """Loads PhoWhisper on first use and transcribes audio files."""

    model_name: str = "vinai/PhoWhisper-small"
    language: str = "vi"
    device: str = "cpu"
    max_duration_s: float = MAX_DURATION_S

    _pipeline: Any = field(default=None, init=False, repr=False)
    _load_error: str | None = field(default=None, init=False)
    _load_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _transcriptions: int = field(default=0, init=False)

    # ------------------------------------------------------------- status --
    @property
    def loaded(self) -> bool:
        return self._pipeline is not None

    @property
    def available(self) -> bool:
        """True when transcription could plausibly succeed right now."""
        if self._pipeline is not None:
            return True
        if self._load_error is not None:
            return False
        return self.dependencies_installed()

    @staticmethod
    def dependencies_installed() -> bool:
        import importlib.util

        return all(
            importlib.util.find_spec(m) is not None for m in ("transformers", "torch")
        )

    def status(self) -> dict[str, Any]:
        return {
            "engine": "phowhisper",
            "model": self.model_name,
            "language": self.language,
            "device": self.device,
            "loaded": self.loaded,
            "available": self.available,
            "dependencies_installed": self.dependencies_installed(),
            "load_error": self._load_error,
            "transcriptions": self._transcriptions,
            "ffmpeg": bool(shutil.which("ffmpeg")),
            "hint": (
                None
                if self.available
                else "pip install '.[stt]' to enable Vietnamese speech recognition"
            ),
        }

    # --------------------------------------------------------------- load --
    async def ensure_loaded(self) -> None:
        if self._pipeline is not None:
            return
        async with self._load_lock:
            if self._pipeline is not None:
                return
            if not self.dependencies_installed():
                self._load_error = (
                    "transformers/torch are not installed. "
                    "Run: pip install '.[stt]' (several GB of dependencies)"
                )
                raise STTUnavailable(self._load_error)
            # Model loading is CPU-bound and slow; keep it off the event loop.
            await asyncio.get_running_loop().run_in_executor(None, self._load_blocking)

    def _load_blocking(self) -> None:
        started = time.perf_counter()
        try:
            from transformers import pipeline  # noqa: PLC0415 - deliberately lazy

            log.info("stt: loading %s on %s (first run downloads the model)", self.model_name, self.device)
            self._pipeline = pipeline(
                "automatic-speech-recognition",
                model=self.model_name,
                device=-1 if self.device == "cpu" else 0,
                chunk_length_s=30,
            )
            log.info("stt: model ready in %.1fs", time.perf_counter() - started)
        except Exception as exc:
            self._load_error = f"{type(exc).__name__}: {exc}"
            log.error("stt: could not load %s: %s", self.model_name, self._load_error)
            raise STTUnavailable(self._load_error) from exc

    # --------------------------------------------------------- transcribe --
    async def transcribe(self, audio_path: Path) -> TranscriptionResult:
        """Transcribe an audio file, converting it to 16 kHz mono WAV first."""
        audio_path = Path(audio_path)
        if not audio_path.exists():
            raise STTError(f"audio file not found: {audio_path}")

        await self.ensure_loaded()
        wav_path, duration = await asyncio.get_running_loop().run_in_executor(
            None, self._prepare_audio, audio_path
        )
        if duration and duration > self.max_duration_s:
            raise STTError(
                f"audio is {duration:.1f}s long; the limit is {self.max_duration_s:.0f}s"
            )
        try:
            out = await asyncio.get_running_loop().run_in_executor(
                None, self._transcribe_blocking, wav_path
            )
        finally:
            if wav_path != audio_path:
                wav_path.unlink(missing_ok=True)

        self._transcriptions += 1
        return TranscriptionResult(
            text=out.strip(),
            language=self.language,
            model=self.model_name,
            engine="phowhisper",
            duration_s=duration,
        )

    def _transcribe_blocking(self, wav_path: Path) -> str:
        assert self._pipeline is not None
        # Pass samples, not a path. Handed a filename, the transformers ASR
        # pipeline shells out to ffmpeg to decode it -- for *any* file, a 16 kHz
        # mono WAV included. That would make ffmpeg a hard requirement and the
        # "or upload 16 kHz mono WAV" fallback below a lie. By the time we get
        # here _prepare_audio has guaranteed 16 kHz mono, so we can read the
        # frames ourselves and hand over the array.
        audio = self._read_wav_mono(wav_path)
        result = self._pipeline(
            {"raw": audio, "sampling_rate": TARGET_SAMPLE_RATE},
            generate_kwargs={"language": self.language, "task": "transcribe"},
        )
        if isinstance(result, dict):
            return str(result.get("text", ""))
        if isinstance(result, list) and result:
            return str(result[0].get("text", ""))
        return str(result)

    @staticmethod
    def _read_wav_mono(path: Path):
        """Read a mono PCM WAV into float32 samples in [-1, 1].

        Only the formats _prepare_audio can produce are supported, because
        that is the only caller: 8-, 16- and 32-bit PCM, one channel.
        """
        import numpy as np  # noqa: PLC0415 - heavy, and only needed on this path

        with wave.open(str(path), "rb") as w:
            channels, width, frames = w.getnchannels(), w.getsampwidth(), w.readframes(w.getnframes())
        if width == 2:
            data = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
        elif width == 4:
            data = np.frombuffer(frames, dtype="<i4").astype(np.float32) / 2147483648.0
        elif width == 1:
            # 8-bit WAV is unsigned, centred on 128.
            data = (np.frombuffer(frames, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
        else:
            raise STTError(f"unsupported WAV sample width: {width * 8}-bit")
        if channels > 1:
            data = data.reshape(-1, channels).mean(axis=1)
        return data

    # -------------------------------------------------------- audio prep --
    def _prepare_audio(self, path: Path) -> tuple[Path, float | None]:
        """Return a 16 kHz mono WAV plus its duration.

        Browsers record WebM/Opus, which the ASR pipeline cannot read directly,
        so ffmpeg converts it. A WAV that is already 16 kHz mono is passed
        straight through.
        """
        if path.suffix.lower() == ".wav":
            try:
                with wave.open(str(path), "rb") as w:
                    duration = w.getnframes() / float(w.getframerate() or TARGET_SAMPLE_RATE)
                    if w.getframerate() == TARGET_SAMPLE_RATE and w.getnchannels() == 1:
                        return path, duration
            except wave.Error:
                pass  # not a readable WAV; let ffmpeg try

        if not shutil.which("ffmpeg"):
            raise STTError(
                f"cannot decode {path.suffix or 'this audio'}: ffmpeg is not installed. "
                "Install it (brew install ffmpeg / apt install ffmpeg), or send "
                "16 kHz mono WAV, which is decoded without ffmpeg."
            )

        # mkstemp hands back an open descriptor as well as the name. Close it at
        # once: on Windows a file with an open handle cannot be deleted, so
        # leaving it open made every browser recording fail with
        # "PermissionError: [WinError 32]" when the temp WAV was cleaned up.
        fd, name = tempfile.mkstemp(suffix=".wav", prefix="homepilot-stt-")
        os.close(fd)
        out = Path(name)
        proc = subprocess.run(
            [
                "ffmpeg", "-nostdin", "-y", "-i", str(path),
                "-ar", str(TARGET_SAMPLE_RATE), "-ac", "1", "-f", "wav", str(out),
            ],
            capture_output=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            out.unlink(missing_ok=True)
            tail = proc.stderr.decode(errors="replace")[-300:]
            raise STTError(f"ffmpeg could not decode the audio: {tail}")
        try:
            with wave.open(str(out), "rb") as w:
                duration = w.getnframes() / float(w.getframerate())
        except wave.Error:
            duration = None
        return out, duration


@dataclass
class EchoSTTService:
    """Deterministic stand-in used by tests and offline demos.

    Returns a fixed Vietnamese phrase so the upload -> transcribe -> chat path
    can be exercised end to end without downloading a multi-gigabyte model.
    """

    text: str = "bật đèn màu xanh"
    model_name: str = "mock-echo"
    language: str = "vi"

    @property
    def available(self) -> bool:
        return True

    @property
    def loaded(self) -> bool:
        return True

    def status(self) -> dict[str, Any]:
        return {
            "engine": "mock-echo", "model": self.model_name, "language": self.language,
            "loaded": True, "available": True, "dependencies_installed": True,
            "load_error": None, "transcriptions": 0,
            "hint": "mock STT: returns a fixed phrase, no audio is analysed",
        }

    async def ensure_loaded(self) -> None:
        return None

    async def transcribe(self, audio_path: Path) -> TranscriptionResult:
        size = Path(audio_path).stat().st_size if Path(audio_path).exists() else 0
        return TranscriptionResult(
            text=self.text, language=self.language, model=self.model_name,
            engine="mock-echo", duration_s=round(size / 32000, 2) if size else None,
        )
