"""DeepSeek ASR engine and the PhoWhisper fallback chain. No network: the
DeepSeek endpoint is an httpx.MockTransport."""

from __future__ import annotations

import wave
from pathlib import Path

import httpx
import pytest
from homepilot_ai.stt import (
    DeepSeekASRService,
    EchoSTTService,
    FallbackSTTService,
    STTError,
    STTUnavailable,
)


def wav(tmp_path: Path, seconds: float = 0.5) -> Path:
    p = tmp_path / "cmd.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(16000 * seconds))
    return p


def service(handler, key: str = "sk-test") -> DeepSeekASRService:
    return DeepSeekASRService(api_key=key, transport=httpx.MockTransport(handler))


class TestDeepSeekASR:
    async def test_posts_the_wav_with_bearer_auth_and_returns_the_text(self, tmp_path):
        seen = {}

        def handler(req: httpx.Request) -> httpx.Response:
            seen["url"] = str(req.url)
            seen["auth"] = req.headers.get("authorization")
            seen["body"] = req.content
            return httpx.Response(200, json={"request_id": "r1", "text": " bật quạt. ", "duration_ms": 500})

        out = await service(handler).transcribe(wav(tmp_path))
        assert out.text == "bật quạt."
        assert out.engine == "deepseek"
        assert seen["url"] == "https://api.deepseek.com/v1/tools/asr"
        assert seen["auth"] == "Bearer sk-test"
        assert b'name="file"' in seen["body"] and b"RIFF" in seen["body"]

    async def test_no_key_is_unavailable(self, tmp_path):
        svc = DeepSeekASRService(api_key="")
        assert svc.available is False
        with pytest.raises(STTUnavailable):
            await svc.transcribe(wav(tmp_path))

    @pytest.mark.parametrize("code", [401, 429, 503, 504])
    async def test_service_side_failures_are_unavailable(self, tmp_path, code):
        svc = service(lambda r: httpx.Response(code, text="nope"))
        with pytest.raises(STTUnavailable):
            await svc.transcribe(wav(tmp_path))
        assert str(code) in svc.status()["last_error"]

    async def test_a_rejected_recording_is_an_stt_error(self, tmp_path):
        svc = service(lambda r: httpx.Response(400, text="unsupported audio"))
        with pytest.raises(STTError) as exc:
            await svc.transcribe(wav(tmp_path))
        assert not isinstance(exc.value, STTUnavailable)

    async def test_status_says_audio_leaves_the_machine(self):
        assert "deepseek" in service(lambda r: httpx.Response(200)).status()["privacy"]


class TestFallback:
    async def test_uses_deepseek_when_it_works(self, tmp_path):
        reply = {"request_id": "r", "text": "tắt đèn", "duration_ms": 1}
        primary = service(lambda r: httpx.Response(200, json=reply))
        chain = FallbackSTTService(primary=primary, fallback=EchoSTTService(text="fallback"))
        assert (await chain.transcribe(wav(tmp_path))).text == "tắt đèn"
        assert chain.status()["fallbacks_used"] == 0

    async def test_falls_back_when_deepseek_is_down(self, tmp_path):
        primary = service(lambda r: httpx.Response(503, text="busy"))
        chain = FallbackSTTService(primary=primary, fallback=EchoSTTService(text="bật đèn"))
        out = await chain.transcribe(wav(tmp_path))
        assert out.text == "bật đèn" and out.engine == "mock-echo"
        assert chain.status()["fallbacks_used"] == 1

    async def test_falls_back_with_no_key(self, tmp_path):
        chain = FallbackSTTService(
            primary=DeepSeekASRService(api_key=""), fallback=EchoSTTService(text="x")
        )
        assert (await chain.transcribe(wav(tmp_path))).engine == "mock-echo"

    async def test_a_bad_recording_does_not_fall_back(self, tmp_path):
        primary = service(lambda r: httpx.Response(400, text="unsupported audio"))
        chain = FallbackSTTService(primary=primary, fallback=EchoSTTService())
        with pytest.raises(STTError):
            await chain.transcribe(wav(tmp_path))


class TestGatewayWiring:
    async def test_stt_engine_deepseek_builds_the_chain(self, settings):
        from homepilot_gateway.main import create_app

        app = create_app(
            settings.model_copy(
                update={"stt_enabled": True, "stt_engine": "deepseek", "deepseek_api_key": "sk-x"}
            )
        )
        async with app.router.lifespan_context(app):
            assert isinstance(app.state.stt, FallbackSTTService)
            assert app.state.stt.status()["engine"] == "deepseek"

    def test_default_engine_is_local(self):
        """Sending audio off the machine must be opted into, never the default."""
        from homepilot_gateway.config import Settings

        assert Settings.model_fields["stt_engine"].default == "phowhisper"

    async def test_stt_engine_phowhisper_is_local_only(self, settings):
        from homepilot_ai.stt import PhoWhisperService
        from homepilot_gateway.main import create_app

        app = create_app(
            settings.model_copy(update={"stt_enabled": True, "stt_engine": "phowhisper"})
        )
        async with app.router.lifespan_context(app):
            assert isinstance(app.state.stt, PhoWhisperService)
