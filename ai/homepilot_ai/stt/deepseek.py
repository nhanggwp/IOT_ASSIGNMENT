"""DeepSeek's hosted speech-to-text, and a fallback chain in front of it.

``POST https://api.deepseek.com/v1/tools/asr`` takes one multipart field,
``file``: 16-bit PCM WAV or Ogg Opus, at most 8 MiB and 120 s. The language is
detected from the audio (Vietnamese is supported) and the reply is
``{"request_id", "text", "duration_ms"}``. Billing is per second of audio.

Browser recordings are WebM/Opus, which the endpoint does not accept, so they
go through the same ffmpeg conversion to 16 kHz mono WAV as PhoWhisper's.

Measured on six Vietnamese commands spoken by the Windows "An" TTS voice
(see docs/TEST_RESULTS.md): DeepSeek 5/6 exact at ~1.2 s each, PhoWhisper-small
4/6 at ~6.6 s on this laptop's CPU. Both are synthetic-voice numbers.

Using this engine sends the user's audio to DeepSeek; PhoWhisper keeps it on
the machine. That is why the choice is a setting and not a silent default.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from .service import STTError, STTUnavailable, TranscriptionResult, prepare_audio

log = logging.getLogger("homepilot.stt.deepseek")

MAX_BYTES = 8 * 1024 * 1024
MAX_DURATION_S = 120.0


@dataclass
class DeepSeekASRService:
    """Transcribes through DeepSeek's ``/v1/tools/asr`` endpoint."""

    api_key: str = ""
    base_url: str = "https://api.deepseek.com"
    timeout_s: float = 60.0
    language: str = "vi"  # reported only; the endpoint detects the language itself
    model_name: str = "deepseek-asr"
    #: Tests pass an ``httpx.MockTransport``; production leaves it None.
    transport: Any = field(default=None, repr=False)

    _transcriptions: int = field(default=0, init=False)
    _last_error: str | None = field(default=None, init=False)
    _last_latency_s: float | None = field(default=None, init=False)

    @property
    def available(self) -> bool:
        return bool(self.api_key.strip())

    @property
    def loaded(self) -> bool:
        return self.available  # nothing to load: the model is remote

    def status(self) -> dict[str, Any]:
        return {
            "engine": "deepseek",
            "model": self.model_name,
            "language": self.language,
            "loaded": self.loaded,
            "available": self.available,
            "dependencies_installed": True,
            "load_error": None if self.available else "DEEPSEEK_API_KEY is not set",
            "last_error": self._last_error,
            "last_latency_s": self._last_latency_s,
            "transcriptions": self._transcriptions,
            "privacy": "audio is sent to api.deepseek.com",
            "hint": None if self.available else "set DEEPSEEK_API_KEY in .env",
        }

    async def ensure_loaded(self) -> None:
        if not self.available:
            raise STTUnavailable("DEEPSEEK_API_KEY is not set")

    async def transcribe(self, audio_path: Path) -> TranscriptionResult:
        audio_path = Path(audio_path)
        if not audio_path.exists():
            raise STTError(f"audio file not found: {audio_path}")
        await self.ensure_loaded()

        wav_path, duration = await asyncio.get_running_loop().run_in_executor(
            None, prepare_audio, audio_path
        )
        try:
            if duration and duration > MAX_DURATION_S:
                raise STTError(f"audio is {duration:.1f}s long; DeepSeek accepts up to 120s")
            data = wav_path.read_bytes()
            if len(data) > MAX_BYTES:
                raise STTError("audio is larger than DeepSeek's 8 MiB limit")
            text = await self._post(wav_path.name, data)
        finally:
            if wav_path != audio_path:
                wav_path.unlink(missing_ok=True)

        self._transcriptions += 1
        return TranscriptionResult(
            text=text.strip(), language=self.language, model=self.model_name,
            engine="deepseek", duration_s=duration,
        )

    async def _post(self, name: str, data: bytes) -> str:
        url = f"{self.base_url.rstrip('/')}/v1/tools/asr"
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s, transport=self.transport) as client:
                r = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    files={"file": (name, data, "audio/wav")},
                )
        except httpx.HTTPError as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"
            raise STTUnavailable(f"could not reach DeepSeek ASR: {self._last_error}") from exc
        self._last_latency_s = round(time.perf_counter() - started, 2)

        if r.status_code != 200:
            self._last_error = f"HTTP {r.status_code}: {r.text[:200]}"
            # 401/429/5xx say nothing about this recording: let a fallback try.
            if r.status_code in (401, 403, 408, 429) or r.status_code >= 500:
                raise STTUnavailable(f"DeepSeek ASR unavailable ({self._last_error})")
            raise STTError(f"DeepSeek ASR rejected the audio ({self._last_error})")
        self._last_error = None
        try:
            return str(r.json()["text"])
        except (ValueError, KeyError) as exc:
            raise STTError(f"unexpected DeepSeek ASR reply: {r.text[:200]}") from exc


@dataclass
class FallbackSTTService:
    """Tries ``primary``; if it is unavailable, transcribes with ``fallback``.

    Only *unavailability* falls through (no key, network down, rate limit,
    server error). A recording the primary rejected as invalid is reported as
    is: the fallback would only fail on it again, more slowly.
    """

    primary: Any
    fallback: Any
    _fallbacks_used: int = field(default=0, init=False)

    @property
    def available(self) -> bool:
        return self.primary.available or self.fallback.available

    @property
    def loaded(self) -> bool:
        return self.primary.loaded or self.fallback.loaded

    def status(self) -> dict[str, Any]:
        out = dict(self.primary.status())
        out["available"] = self.available
        out["fallback"] = self.fallback.status()
        out["fallbacks_used"] = self._fallbacks_used
        return out

    async def ensure_loaded(self) -> None:
        if self.primary.available:
            return
        await self.fallback.ensure_loaded()

    async def transcribe(self, audio_path: Path) -> TranscriptionResult:
        if self.primary.available:
            try:
                return await self.primary.transcribe(audio_path)
            except STTUnavailable as exc:
                log.warning("stt: %s -- falling back to %s", exc, type(self.fallback).__name__)
        self._fallbacks_used += 1
        return await self.fallback.transcribe(audio_path)
