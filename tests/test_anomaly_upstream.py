"""The anomaly detector's verdicts reach CoreIOT, not just the local dashboard.

T09 asks for AI on the gateway that detects events *and sends the results to
the server*. The detector already scored every sample, but the score stopped
at the WebSocket bus and the local MQTT broker; CoreIOT only ever saw the raw
sensor readings. These tests pin the upstream half down: every verdict is
forwarded, normal ones included, and the payload is the flat key/value shape
the ThingsBoard device API stores one row per key for.

The verdict must ride in the SAME telemetry message as the readings. The first
version sent it as a message of its own; the live CoreIOT rule chain read that
message's missing ``temperature_c`` as "not hot", cleared the temperature alarm
and sent ``setFanState false``, and the next sample raised the alarm again --
the fan flapped on/off and a notification went out per sample.
"""

from __future__ import annotations

from typing import Any

import pytest
from homepilot_contracts import AnomalyEvent, SensorReadings, TelemetryMessage
from homepilot_gateway.bus import EventBus
from homepilot_gateway.coreiot.client import CoreIotClient, anomaly_values
from homepilot_gateway.registry import DeviceRegistry
from homepilot_gateway.services.telemetry import TelemetryService


class FakeDb:
    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    async def insert_telemetry(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def add_event(self, *args: Any, **kwargs: Any) -> None:
        self.events.append(args)


class FakeMqtt:
    def __init__(self) -> None:
        self.published: list[tuple[str, Any]] = []

    def publish(self, topic: str, payload: Any, **kwargs: Any) -> None:
        self.published.append((topic, payload))


class FakeCoreIot:
    """Records every telemetry message exactly as the client would send it."""

    def __init__(self, *, fail: bool = False) -> None:
        self.messages: list[dict[str, Any]] = []
        self._fail = fail

    async def publish_telemetry(
        self, readings: SensorReadings, ts: int, extra: dict[str, Any] | None = None
    ) -> bool:
        if self._fail:
            raise ConnectionError("CoreIOT went away")
        values = readings.model_dump(mode="json", exclude_none=True)
        values.update(extra or {})
        self.messages.append(values)
        return True

    async def publish_attributes(self, attrs: dict[str, Any]) -> bool:
        return True

    # Gateway API (T15) is out of scope here; tests/test_coreiot_gateway.py.
    async def device_connect(self, *a: Any) -> bool:
        return False

    async def device_disconnect(self, *a: Any) -> bool:
        return False

    async def device_telemetry(self, *a: Any) -> bool:
        return False

    async def device_attributes(self, *a: Any) -> bool:
        return False


class ScriptedDetector:
    """Returns the verdicts it was given, one per sample."""

    def __init__(self, verdicts: list[AnomalyEvent]) -> None:
        self._verdicts = list(verdicts)

    @property
    def ready(self) -> bool:
        return True

    def score(self, readings: SensorReadings) -> AnomalyEvent | None:
        return self._verdicts.pop(0)


def _service(detector: ScriptedDetector, coreiot: FakeCoreIot) -> TelemetryService:
    return TelemetryService(
        registry=DeviceRegistry(),
        db=FakeDb(),  # type: ignore[arg-type]
        bus=EventBus(),
        mqtt=FakeMqtt(),  # type: ignore[arg-type]
        detector=detector,
        coreiot=coreiot,
    )


def _sample(temp: float) -> TelemetryMessage:
    return TelemetryMessage(
        device_id="esp32-sensor-01",
        readings=SensorReadings(temperature_c=temp, humidity_pct=60.0, light_raw=1500, motion=False),
    )


def _verdict(score: float, is_anomaly: bool, reason: str = "") -> AnomalyEvent:
    return AnomalyEvent(device_id="", score=score, is_anomaly=is_anomaly, reason=reason)


class TestVerdictsGoUpstream:
    async def test_normal_and_anomalous_verdicts_are_both_forwarded(self):
        coreiot = FakeCoreIot()
        svc = _service(
            ScriptedDetector([_verdict(0.12, False), _verdict(-0.31, True, "temperature spike")]),
            coreiot,
        )
        await svc.handle_telemetry(_sample(29.0))
        await svc.handle_telemetry(_sample(55.0))

        assert [m["is_anomaly"] for m in coreiot.messages] == [False, True]
        assert [m["anomaly_score"] for m in coreiot.messages] == [0.12, -0.31]
        assert coreiot.messages[1]["anomaly_reason"] == "temperature spike"
        assert "anomaly_reason" not in coreiot.messages[0]

    async def test_one_message_per_sample_and_every_message_carries_the_readings(self):
        """The regression: a verdict-only message cleared the CoreIOT alarm."""
        coreiot = FakeCoreIot()
        svc = _service(
            ScriptedDetector([_verdict(0.1, False), _verdict(-0.3, True, "spike"), _verdict(0.1, False)]),
            coreiot,
        )
        for t in (31.0, 45.0, 31.5):
            await svc.handle_telemetry(_sample(t))

        assert len(coreiot.messages) == 3, "one telemetry message per sample, never two"
        assert all("temperature_c" in m for m in coreiot.messages), \
            "a message without temperature_c reads as 'not hot' to the rule chain"

    async def test_without_a_detector_readings_still_go_up_unchanged(self):
        coreiot = FakeCoreIot()
        svc = TelemetryService(
            registry=DeviceRegistry(), db=FakeDb(), bus=EventBus(), mqtt=FakeMqtt(),  # type: ignore[arg-type]
            coreiot=coreiot,
        )
        await svc.handle_telemetry(_sample(30.0))
        assert coreiot.messages == [
            {"temperature_c": 30.0, "humidity_pct": 60.0, "light_raw": 1500, "motion": False}
        ]

    async def test_a_failing_upstream_does_not_lose_the_local_record(self):
        coreiot = FakeCoreIot(fail=True)
        svc = _service(ScriptedDetector([_verdict(-0.4, True, "spike")]), coreiot)
        await svc.handle_telemetry(_sample(60.0))

        assert svc.anomalies_detected == 1
        assert len(svc._db.events) == 1  # type: ignore[attr-defined]


class TestAnomalyPayloadShape:
    @pytest.fixture
    def sent(self, monkeypatch):
        client = CoreIotClient(access_token="x")
        captured: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(client, "_publish", lambda t, p: captured.append((t, p)) or True)
        return client, captured

    async def test_verdict_is_merged_into_the_readings_point(self, sent):
        client, captured = sent
        extra = anomaly_values(_verdict(0.123456789, False))
        await client.publish_telemetry(SensorReadings(temperature_c=31.2), 1700000000000, extra)
        assert len(captured) == 1
        topic, payload = captured[0]
        assert topic == "v1/devices/me/telemetry"
        assert payload == {
            "ts": 1700000000000,
            "values": {"temperature_c": 31.2, "is_anomaly": False, "anomaly_score": 0.12346},
        }

    def test_anomalous_verdict_carries_reason_and_severity(self):
        event = AnomalyEvent(
            device_id="d", score=-0.3, is_anomaly=True, reason="r" * 400, severity="critical"
        )
        values = anomaly_values(event)
        assert values["is_anomaly"] is True
        assert values["anomaly_severity"] == "critical"
        assert len(values["anomaly_reason"]) == 255
        assert all(not isinstance(v, (dict, list)) for v in values.values())
