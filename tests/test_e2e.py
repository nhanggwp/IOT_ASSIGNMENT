"""End-to-end demonstration of the whole HomePilot path.

This is the spec's ten-step flow, run as one test against real components:

  1. a virtual ESP32 publishes a sensor reading over MQTT
  2. the broker delivers it to the gateway
  3. the gateway records it and updates the device registry
  4. a dashboard client sees it (REST snapshot and the live WebSocket)
  5. the user speaks "Bật đèn màu xanh"; the audio is uploaded
  6. speech-to-text turns it into Vietnamese text
  7. the LLM turns that text into a set_light tool call
  8. the gateway publishes the command to MQTT and waits
  9. the virtual ESP32 applies it, then acks and publishes retained state
 10. the dashboard shows the new state, confirmed by the device

Only two things are substituted, and both for reasons of cost rather than
convenience: DeepSeek is a scripted transport (no API key, deterministic), and
speech-to-text is the echo service (PhoWhisper is a ~1 GB download). Everything
between them is the real code path -- a real broker, real MQTT round-trips,
real SQLite writes, the real HTTP API. Nothing writes device state directly.
"""

from __future__ import annotations

import asyncio
import contextlib
import json

import httpx
import pytest
import uvicorn
import websockets
from conftest import free_port, wait_for
from homepilot_ai.llm import DeepSeekAgent
from homepilot_ai.stt import EchoSTTService
from homepilot_contracts import PowerState

pytestmark = [pytest.mark.integration, pytest.mark.slow]


SPOKEN_COMMAND = "bật đèn màu xanh"


def scripted_deepseek() -> httpx.MockTransport:
    """A DeepSeek that answers the blue-light request with one tool call."""
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        already_called = any(m.get("role") == "tool" for m in body["messages"])
        if already_called:
            return httpx.Response(200, json={
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": "Mình đã bật đèn màu xanh dương. Bạn cần gì nữa không?",
                    },
                    "finish_reason": "stop",
                }],
                "usage": {"total_tokens": 180},
            })
        return httpx.Response(200, json={
            "choices": [{
                "message": {
                    "role": "assistant", "content": "",
                    "tool_calls": [{
                        "id": "call_e2e", "type": "function",
                        "function": {
                            "name": "set_light",
                            "arguments": json.dumps({"state": "on", "color": "xanh"}),
                        },
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {"total_tokens": 120},
        })

    return httpx.MockTransport(handler)


@pytest.fixture
async def live(app, virtual_device):
    """The app behind a real HTTP/WebSocket server, with STT and the LLM wired."""
    app.state.stt = EchoSTTService(text=SPOKEN_COMMAND)
    app.state.agent = DeepSeekAgent(
        api_key="e2e-test-key",
        tools=app.state.tool_registry,
        client=httpx.AsyncClient(transport=scripted_deepseek()),
    )

    port = free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off")
    )
    task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)
    assert server.started, "uvicorn did not start"

    base = f"http://127.0.0.1:{port}"
    async with httpx.AsyncClient(base_url=base, timeout=30.0) as http:
        yield {"http": http, "ws": f"ws://127.0.0.1:{port}/ws", "device": virtual_device, "app": app}

    server.should_exit = True
    server.force_exit = True
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
        await asyncio.wait_for(task, timeout=5)


async def recv_until(ws, type_: str, *, timeout: float = 15.0) -> dict:
    async with asyncio.timeout(timeout):
        while True:
            frame = json.loads(await ws.recv())
            if frame.get("type") == type_:
                return frame


class TestVoiceToLightEndToEnd:
    async def test_the_full_ten_step_flow(self, live, capsys):
        http, device, app = live["http"], live["device"], live["app"]
        steps: list[str] = []

        async with websockets.connect(live["ws"]) as ws:
            snapshot = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            assert snapshot["type"] == "snapshot"
            steps.append("0. dashboard connected and received a snapshot")

            # --- 1-2. sensor publishes; the broker delivers it ----------------
            published = device.tick()
            assert published is not None
            temp_published = published.readings.temperature_c
            steps.append(f"1-2. sensor published {temp_published:.2f}C over MQTT")

            # --- 3. the gateway records it ------------------------------------
            await wait_for(
                lambda: app.state.registry.latest_readings() is not None,
                what="gateway ingest",
            )
            rows = await app.state.db.telemetry_history(limit=5)
            assert rows, "telemetry must be persisted, not just held in memory"
            assert rows[-1]["temperature_c"] == pytest.approx(temp_published, abs=0.01)
            steps.append("3. gateway updated the registry and wrote to SQLite")

            # --- 4. the dashboard sees it, by REST and over the socket --------
            frame = await recv_until(ws, "telemetry")
            assert frame["data"]["readings"]["temperature_c"] == pytest.approx(
                temp_published, abs=0.01
            )
            r = await http.get("/api/devices")
            assert r.status_code == 200
            assert any(d["device_id"] == device.device_id for d in r.json()["devices"])
            steps.append("4. dashboard received the reading by WebSocket and REST")

            # --- 5-6. the user speaks; speech-to-text transcribes -------------
            r = await http.post(
                "/api/stt/transcribe",
                files={"file": ("voice.webm", b"\x1a\x45\xdf\xa3pretend-opus-audio", "audio/webm")},
            )
            assert r.status_code == 200, r.text
            transcript = r.json()["text"]
            assert transcript == SPOKEN_COMMAND
            steps.append(f"5-6. audio uploaded and transcribed as {transcript!r}")

            # Preconditions for the thing we are about to prove.
            assert device.light.state is PowerState.OFF
            assert device.commands_handled == 0

            # --- 7-9. the LLM decides, MQTT carries it, the device applies ----
            r = await http.post("/api/ai/chat", json={"message": transcript})
            assert r.status_code == 200, r.text
            chat = r.json()

            assert len(chat["tool_calls"]) == 1, chat
            call = chat["tool_calls"][0]
            assert call["name"] == "set_light"
            assert call["arguments"]["color"] == "xanh"
            steps.append("7. the model chose set_light(state=on, color=xanh)")

            assert call["result"]["acknowledged"] is True, \
                "the gateway must not report success without a device ack"
            assert device.commands_handled == 1, \
                "the command must have arrived over MQTT, not by a direct state write"
            steps.append("8-9. command travelled over MQTT; the device acked it")

            # The device itself, not the gateway's belief about it.
            assert device.light.state is PowerState.ON
            assert device.light.color.to_hex() == "#0000ff", \
                "bare 'xanh' resolves to blue on an RGB lamp"
            steps.append("9. the virtual ESP32's LED is ON and blue")

            # --- 10. the dashboard shows the confirmed state ------------------
            state_frame = await recv_until(ws, "device_state")
            shown = state_frame["data"]["device"]
            assert shown["light"]["state"] == "on"
            assert shown["light"]["color"] == {"r": 0, "g": 0, "b": 255}
            assert shown["light"]["color_hex"] == "#0000ff"

            r = await http.get("/api/devices")
            rest = next(
                d for d in r.json()["devices"] if d["device_id"] == device.device_id
            )
            assert rest["light"]["state"] == "on"
            assert rest["light"]["color_hex"] == "#0000ff"
            steps.append("10. dashboard shows light=on #0000ff, confirmed by the device")

            # The assistant's words, and the audit trail behind them.
            assert "xanh" in chat["text"]
            commands = await app.state.db.recent_commands(limit=5)
            audit = commands[0]
            assert audit["action"] == "set_light"
            assert audit["ack_status"] in ("applied", "accepted"), audit
            assert audit["issued_by"] == "llm"
            assert audit["latency_ms"] is not None and audit["latency_ms"] >= 0
            assert audit["error"] is None
            steps.append(
                f"+  audit log: {audit['action']} by {audit['issued_by']}, "
                f"{audit['ack_status']} in {audit['latency_ms']} ms"
            )

        with capsys.disabled():
            print("\n  HomePilot end-to-end flow")
            for line in steps:
                print(f"    {line}")


class TestEndToEndHonesty:
    async def test_with_no_device_the_assistant_does_not_claim_success(self, app):
        """The same flow with nothing listening must report the truth."""
        app.state.agent = DeepSeekAgent(
            api_key="k",
            tools=app.state.tool_registry,
            client=httpx.AsyncClient(transport=scripted_deepseek()),
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=30.0
        ) as http:
            r = await http.post("/api/ai/chat", json={"message": SPOKEN_COMMAND})
            assert r.status_code == 200
            call = r.json()["tool_calls"][0]
            assert call["result"]["acknowledged"] is False
            assert call["result"]["status"] == "timeout"
            assert "CHƯA được thiết bị xác nhận" in call["result"]["advice"]

    async def test_a_sensor_fault_surfaces_instead_of_being_averaged_away(self, live):
        """A stuck sensor must reach the dashboard as an event, not vanish."""
        import joblib
        from homepilot_ai.anomaly import AnomalyDetector
        from homepilot_ai.anomaly.dataset import GeneratorConfig, generate
        from homepilot_ai.anomaly.train import train

        app, device = live["app"], live["device"]

        bundle = train(generate(GeneratorConfig(days=1.0, seed=3))[0], seed=3, source="e2e")
        model_path = app.state.settings.stt_upload_dir.parent / "e2e-model.joblib"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(bundle, model_path)

        detector = AnomalyDetector(model_path=model_path)
        assert detector.ready
        app.state.detector = detector
        app.state.telemetry._detector = detector
        app.state.settings.anomaly_enabled = True

        async with websockets.connect(live["ws"]) as ws:
            await asyncio.wait_for(ws.recv(), timeout=10)  # snapshot

            device.faults.stuck = True
            for _ in range(45):
                device.tick()
                await asyncio.sleep(0.03)

            frame = await recv_until(ws, "anomaly", timeout=20)
            assert frame["data"]["is_anomaly"] is True
            assert "đứng yên" in frame["data"]["reason"], frame["data"]["reason"]
            assert frame["data"]["device_id"] == device.device_id

        events = await app.state.db.recent_events(limit=50)
        assert any("đứng yên" in json.dumps(e, ensure_ascii=False) for e in events), \
            "the fault must be recorded, not only broadcast"
