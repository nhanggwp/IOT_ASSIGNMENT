"""The anomaly detector's verdicts reach CoreIOT, not just the local dashboard.

T09 asks for AI on the gateway that detects events *and sends the results to
the server*. The detector already scored every sample, but the score stopped
at the WebSocket bus and the local MQTT broker; CoreIOT only ever saw the raw
sensor readings. These tests pin the upstream half down: every verdict is
forwarded, normal ones included, and the payload is the flat key/value shape
the ThingsBoard device API stores one row per key for.
"""

from __future__ import annotations

from typing import Any

import pytest
from homepilot_contracts import AnomalyEvent, SensorReadings, TelemetryMessage
from homepilot_gateway.bus import EventBus
from homepilot_gateway.coreiot.client import CoreIotClient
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
    def __init__(self, *, fail_anomaly: bool = False) -> None:
        self.telemetry: list[SensorReadings] = []
        self.anomalies: list[dict[str, Any]] = []
        self._fail_anomaly = fail_anomaly

    async def publish_telemetry(self, readings: SensorReadings, ts: int) -> bool:
        self.telemetry.append(readings)
        return True

    async def publish_attributes(self, attrs: dict[str, Any]) -> bool:
        return True

    async def publish_anomaly(self, event: dict[str, Any]) -> bool:
        if self._fail_anomaly:
            raise ConnectionError("CoreIOT went away")
        self.anomalies.append(event)
        return True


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

        assert [a["is_anomaly"] for a in coreiot.anomalies] == [False, True]
        assert [a["score"] for a in coreiot.anomalies] == [0.12, -0.31]
        assert all(a["device_id"] == "esp32-sensor-01" for a in coreiot.anomalies)
        # The raw readings still go up alongside the verdict.
        assert len(coreiot.telemetry) == 2

    async def test_a_failing_upstream_does_not_lose_the_local_record(self):
        coreiot = FakeCoreIot(fail_anomaly=True)
        svc = _service(ScriptedDetector([_verdict(-0.4, True, "spike")]), coreiot)
        await svc.handle_telemetry(_sample(60.0))

        assert svc.anomalies_detected == 1
        assert len(svc._db.events) == 1  # type: ignore[attr-defined]
        assert len(coreiot.telemetry) == 1, "readings must still be forwarded"


class TestAnomalyPayloadShape:
    @pytest.fixture
    def sent(self, monkeypatch):
        client = CoreIotClient(access_token="x")
        captured: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(client, "_publish", lambda t, p: captured.append((t, p)) or True)
        return client, captured

    async def test_normal_verdict_sends_score_and_flag_only(self, sent):
        client, captured = sent
        await client.publish_anomaly({"ts": 1700000000000, "score": 0.123456789, "is_anomaly": False})
        topic, payload = captured[0]
        assert topic == "v1/devices/me/telemetry"
        assert payload == {
            "ts": 1700000000000,
            "values": {"is_anomaly": False, "anomaly_score": 0.12346},
        }

    async def test_anomalous_verdict_carries_reason_and_severity(self, sent):
        client, captured = sent
        await client.publish_anomaly(
            {"ts": 1, "score": -0.3, "is_anomaly": True, "reason": "r" * 400, "severity": "critical"}
        )
        values = captured[0][1]["values"]
        assert values["is_anomaly"] is True
        assert values["anomaly_severity"] == "critical"
        assert len(values["anomaly_reason"]) == 255
        assert all(not isinstance(v, (dict, list)) for v in values.values())
