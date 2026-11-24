"""Speech-to-text endpoint tests.

PhoWhisper is a ~1 GB download and needs torch plus ffmpeg, so these tests
mock the transcription itself. What is under test is the HTTP contract around
it: upload validation, size limits, suffix allow-list, the honest "unavailable"
path, and the status endpoint that tells the dashboard whether to show the mic
button at all. The real model is exercised separately -- see TEST_RESULTS.md.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from homepilot_ai.stt import EchoSTTService, STTUnavailable, TranscriptionResult
from homepilot_ai.stt.service import PhoWhisperService


class StubSTT:
    """Returns a scripted transcript and records which file it was handed."""

    def __init__(self, text: str = "bật đèn màu xanh", *, fail: Exception | None = None) -> None:
        self.text = text
        self.fail = fail
        self.calls: list[Path] = []
        self.seen_bytes: list[bytes] = []

    @property
    def available(self) -> bool:
        return self.fail is None

    @property
    def loaded(self) -> bool:
        return True

    def status(self) -> dict:
        return {"available": self.available, "loaded": True, "model": "stub"}

    async def ensure_loaded(self) -> None:
        return None

    async def transcribe(self, audio_path: Path) -> TranscriptionResult:
        self.calls.append(audio_path)
        self.seen_bytes.append(Path(audio_path).read_bytes())
        if self.fail is not None:
            raise self.fail
        return TranscriptionResult(
            text=self.text, language="vi", model="stub", engine="stub", duration_s=1.2
        )


@pytest.fixture
def stub_stt(app):
    stub = StubSTT()
    app.state.stt = stub
    return stub


class TestStatusEndpoint:
    async def test_status_reports_availability(self, client, app):
        r = await client.get("/api/stt/status")
        assert r.status_code == 200
        body = r.json()
        assert "available" in body
        # Disabled by STT_ENABLED=false in the test settings, in which case the
        # endpoint reports the reason instead of model details.
        assert body["available"] is False
        assert "disabled" in body["reason"]

    async def test_status_is_honest_when_dependencies_are_missing(self, client, app):
        """The dashboard hides the mic button on this, so it must not lie."""
        app.state.stt = PhoWhisperService()
        r = await client.get("/api/stt/status")
        body = r.json()
        assert body["available"] is (
            PhoWhisperService.dependencies_installed()
        ), "availability must reflect whether transformers/torch are actually importable"
        if not body["available"]:
            assert body.get("hint") or body.get("load_error"), \
                "an unavailable service must say why"


class TestTranscribe:
    async def test_happy_path_returns_the_transcript(self, client, stub_stt):
        r = await client.post(
            "/api/stt/transcribe",
            files={"file": ("voice.webm", b"\x1a\x45\xdf\xa3fake-webm-bytes", "audio/webm")},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["text"] == "bật đèn màu xanh"
        assert body["language"] == "vi"
        assert len(stub_stt.calls) == 1

    async def test_uploaded_bytes_reach_the_service_intact(self, client, stub_stt):
        payload = b"RIFF" + b"\x00" * 512 + b"payload-marker"
        await client.post(
            "/api/stt/transcribe", files={"file": ("a.wav", payload, "audio/wav")}
        )
        assert stub_stt.seen_bytes[0] == payload
        assert stub_stt.calls[0].suffix == ".wav"
        assert not stub_stt.calls[0].exists(), \
            "the upload must be deleted after transcription -- no retained voice recordings"

    @pytest.mark.parametrize(
        "name",
        ["voice.webm", "voice.wav", "voice.mp3", "voice.m4a", "voice.ogg", "voice.flac", "voice.mp4"],
    )
    async def test_accepted_suffixes(self, client, stub_stt, name):
        r = await client.post("/api/stt/transcribe", files={"file": (name, b"abc", "audio/*")})
        assert r.status_code == 200, f"{name} should be accepted"

    @pytest.mark.parametrize("name", ["malware.exe", "notes.txt", "page.html", "archive.zip"])
    async def test_rejected_suffixes_are_415(self, client, stub_stt, name):
        r = await client.post("/api/stt/transcribe", files={"file": (name, b"abc", "application/x")})
        assert r.status_code == 415
        assert "unsupported" in r.json()["detail"]
        assert stub_stt.calls == [], "a rejected upload must never reach the model"

    async def test_empty_upload_is_400(self, client, stub_stt):
        r = await client.post("/api/stt/transcribe", files={"file": ("a.wav", b"", "audio/wav")})
        assert r.status_code == 400
        assert "empty" in r.json()["detail"]

    async def test_oversized_upload_is_413(self, client, stub_stt, app):
        app.state.settings.stt_max_upload_mb = 1
        r = await client.post(
            "/api/stt/transcribe",
            files={"file": ("big.wav", b"\x00" * (2 * 1024 * 1024), "audio/wav")},
        )
        assert r.status_code == 413
        assert "limit" in r.json()["detail"]

    async def test_unavailable_model_returns_503_not_a_fake_transcript(self, client, app):
        """If the model cannot run, say so -- never invent what the user said."""
        app.state.stt = StubSTT(fail=STTUnavailable("transformers is not installed"))
        r = await client.post("/api/stt/transcribe", files={"file": ("a.wav", b"abc", "audio/wav")})
        assert r.status_code == 503
        assert "transformers" in r.json()["detail"]

    async def test_transcription_failure_is_422(self, client, app):
        from homepilot_ai.stt import STTError

        app.state.stt = StubSTT(fail=STTError("ffmpeg could not decode the audio"))
        r = await client.post("/api/stt/transcribe", files={"file": ("a.wav", b"abc", "audio/wav")})
        assert r.status_code == 422
        assert "ffmpeg" in r.json()["detail"]

    async def test_empty_transcript_is_422_not_an_empty_success(self, client, app):
        """Silence must not come back as a successful empty command."""
        app.state.stt = StubSTT(text="")
        r = await client.post("/api/stt/transcribe", files={"file": ("a.wav", b"abc", "audio/wav")})
        assert r.status_code == 422
        assert "Không nhận ra" in r.json()["detail"]

    async def test_missing_file_field_is_422(self, client, stub_stt):
        r = await client.post("/api/stt/transcribe")
        assert r.status_code == 422


class TestEchoService:
    """The MOCK_MODE stand-in, so the voice flow is demonstrable without torch."""

    async def test_echo_returns_a_fixed_vietnamese_phrase(self, tmp_path):
        svc = EchoSTTService()
        assert svc.available is True
        audio = tmp_path / "x.wav"
        audio.write_bytes(b"abc")
        result = await svc.transcribe(audio)
        assert result.text == "bật đèn màu xanh"

    async def test_echo_status_marks_itself_as_a_stub(self, tmp_path):
        status = EchoSTTService().status()
        assert status["available"] is True
        assert status["engine"] == "mock-echo"
        assert "no audio is analysed" in status["hint"], \
            "the stub must identify itself as not a real model"


class TestAudioPreparation:
    def test_prepare_audio_requires_ffmpeg_for_compressed_input(self, tmp_path):
        """A missing ffmpeg must raise a clear error, not a cryptic one."""
        svc = PhoWhisperService()
        src = tmp_path / "clip.webm"
        src.write_bytes(b"\x1a\x45\xdf\xa3not-really-webm")
        import shutil

        if shutil.which("ffmpeg") is None:
            with pytest.raises(Exception) as exc:
                svc._prepare_audio(src)
            assert "ffmpeg" in str(exc.value).lower()
        else:
            pytest.skip("ffmpeg is installed; the missing-ffmpeg path cannot be exercised here")

    def test_wav_input_needs_no_conversion(self, tmp_path):
        """A 16 kHz mono WAV is usable as-is, which is the no-ffmpeg workaround."""
        import wave

        src = tmp_path / "clip.wav"
        with wave.open(str(src), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x00\x00" * 16000)  # one second of silence

        prepared, duration = PhoWhisperService()._prepare_audio(src)
        assert prepared == src, "a 16 kHz mono .wav must be passed through, not sent to ffmpeg"
        assert duration == pytest.approx(1.0)

    def test_wrong_rate_wav_still_needs_conversion(self, tmp_path):
        """44.1 kHz stereo is what a desktop recorder produces; it must be resampled."""
        import shutil
        import wave

        src = tmp_path / "cd.wav"
        with wave.open(str(src), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(44100)
            w.writeframes(b"\x00\x00\x00\x00" * 4410)

        if shutil.which("ffmpeg") is None:
            with pytest.raises(Exception, match="ffmpeg"):
                PhoWhisperService()._prepare_audio(src)
        else:
            prepared, _ = PhoWhisperService()._prepare_audio(src)
            assert prepared != src


class TestWavDecoding:
    """`_read_wav_mono` is what keeps ffmpeg optional.

    Handed a filename, the transformers ASR pipeline shells out to ffmpeg for
    every file, a 16 kHz mono WAV included -- so the service reads the frames
    itself and passes samples. If this regressed, the documented "send 16 kHz
    mono WAV instead" fallback would quietly stop working on any machine
    without ffmpeg, which is exactly the machine the fallback exists for.
    """

    @staticmethod
    def _write(path: Path, *, channels: int, width: int, frames: bytes, rate: int = 16_000) -> Path:
        import wave

        with wave.open(str(path), "wb") as w:
            w.setnchannels(channels)
            w.setsampwidth(width)
            w.setframerate(rate)
            w.writeframes(frames)
        return path

    def test_16bit_mono_is_scaled_to_unit_range(self, tmp_path: Path) -> None:
        import struct

        peaks = [0, 32767, -32768, 16384]
        wav = self._write(
            tmp_path / "a.wav", channels=1, width=2,
            frames=b"".join(struct.pack("<h", v) for v in peaks),
        )
        got = PhoWhisperService._read_wav_mono(wav)

        assert len(got) == len(peaks)
        assert str(got.dtype) == "float32"
        assert got.max() <= 1.0 and got.min() >= -1.0
        assert got[0] == pytest.approx(0.0)
        assert got[1] == pytest.approx(1.0, abs=1e-4)
        assert got[2] == pytest.approx(-1.0)
        assert got[3] == pytest.approx(0.5)

    def test_stereo_is_downmixed_to_one_channel(self, tmp_path: Path) -> None:
        import struct

        # Two frames, L/R per frame: (1.0, -1.0) averages to 0, (0.5, 0.5) stays.
        frames = struct.pack("<hhhh", 32767, -32768, 16384, 16384)
        wav = self._write(tmp_path / "s.wav", channels=2, width=2, frames=frames)
        got = PhoWhisperService._read_wav_mono(wav)

        assert len(got) == 2, "a 2-channel file must collapse to one sample per frame"
        assert got[0] == pytest.approx(0.0, abs=1e-4)
        assert got[1] == pytest.approx(0.5)

    def test_8bit_is_recentred_not_treated_as_signed(self, tmp_path: Path) -> None:
        # 8-bit WAV is unsigned with silence at 128, so a naive signed read
        # would turn silence into full-scale noise.
        wav = self._write(tmp_path / "e.wav", channels=1, width=1, frames=bytes([128, 255, 0]))
        got = PhoWhisperService._read_wav_mono(wav)

        assert got[0] == pytest.approx(0.0)
        assert got[1] == pytest.approx(0.9921875)
        assert got[2] == pytest.approx(-1.0)

    def test_unsupported_width_is_refused_clearly(self, tmp_path: Path) -> None:
        from homepilot_ai.stt import STTError

        wav = self._write(tmp_path / "w.wav", channels=1, width=3, frames=b"\x00\x00\x00")
        with pytest.raises(STTError, match="24-bit"):
            PhoWhisperService._read_wav_mono(wav)
