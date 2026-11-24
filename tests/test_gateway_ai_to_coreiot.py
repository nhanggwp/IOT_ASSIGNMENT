"""Course T09: the gateway's AI result has to reach the server.

The requirement is three verbs -- analyse, detect, *send the result to the
server*. The first two were covered by test_ml.py; the third was not wired at
all (``CoreIotClient.publish_anomaly`` existed and nothing called it). These
tests pin the pipeline's side of that: what is sent to CoreIOT, and when.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from homepilot_contracts import AnomalyEvent, SensorReadings


class FakeDetector:
    """Returns a scripted verdict per call: True = anomaly, False = normal."""

    ready = True

    def __init__(self, verdicts: list[bool]) -> None:
        self._verdicts = list(verdicts)

    def score(self, readings: SensorReadings) -> AnomalyEvent:
        bad = self._verdicts.pop(0)
        return AnomalyEvent(
            device_id="unknown",
            score=-0.2 if bad else 0.1,
            is_anomaly=bad,
            severity="critical" if bad else "info",
            reason="nhiệt độ 78.0°C ngoài dải hợp lý" if bad else "",
        )


class FakeCoreIot:
    def __init__(self, *, fail: bool = False) -> None:
        self.anomalies: list[dict[str, Any]] = []
        self.fail = fail

    async def publish_telemetry(self, readings: SensorReadings, ts: int) -> bool:
        return True

    async def publish_attributes(self, attrs: dict[str, Any]) -> bool:
        return True

    async def publish_anomaly(self, event: dict[str, Any]) -> bool:
        if self.fail:
            raise ConnectionError("CoreIOT unreachable")
        self.anomalies.append(event)
        return True


class FakeDb:
    def __init__(self) -> None:
        self.events: list[tuple] = []

    async def add_event(self, *args: Any, **kwargs: Any) -> None:
        self.events.append((args, kwargs))


class Sink:
    def emit(self, *args: Any, **kwargs: Any) -> None:
        pass

    def publish(self, *args: Any, **kwargs: Any) -> None:
        pass


def make_service(verdicts: list[bool], coreiot: FakeCoreIot | None):
    from homepilot_gateway.services.telemetry import TelemetryService

    return TelemetryService(
        registry=[],  # type: ignore[arg-type] -- only len() is taken, by stats()
        db=FakeDb(),  # type: ignore[arg-type]
        bus=Sink(),  # type: ignore[arg-type]
        mqtt=Sink(),  # type: ignore[arg-type]
        detector=FakeDetector(verdicts),
        coreiot=coreiot,
    )


def sample(device_id: str = "esp32-sensor-01") -> SimpleNamespace:
    return SimpleNamespace(
        device_id=device_id,
        readings=SensorReadings(temperature_c=28.0, humidity_pct=60.0, light_raw=2000),
    )


async def run(service, n: int, device_id: str = "esp32-sensor-01") -> None:
    for _ in range(n):
        await service._run_detector(sample(device_id))


class TestAnomalyResultReachesCoreIot:
    async def test_an_anomaly_is_sent_with_its_reason(self):
        coreiot = FakeCoreIot()
        service = make_service([True], coreiot)
        await run(service, 1)

        assert len(coreiot.anomalies) == 1
        sent = coreiot.anomalies[0]
        assert sent["is_anomaly"] is True
        assert sent["device_id"] == "esp32-sensor-01"
        assert "ngoài dải" in sent["reason"]
        assert service.stats()["anomaly_results_sent_to_coreiot"] == 1

    async def test_recovery_is_sent_once_so_the_server_clears_the_alert(self):
        coreiot = FakeCoreIot()
        service = make_service([True, True, False, False, False], coreiot)
        await run(service, 5)

        verdicts = [e["is_anomaly"] for e in coreiot.anomalies]
        assert verdicts == [True, True, False], (
            "every anomaly, then exactly one all-clear -- not one per normal sample"
        )

    async def test_a_normal_room_sends_nothing(self):
        coreiot = FakeCoreIot()
        service = make_service([False] * 10, coreiot)
        await run(service, 10)
        assert coreiot.anomalies == []

    async def test_devices_are_tracked_separately(self):
        coreiot = FakeCoreIot()
        service = make_service([True, False], coreiot)
        await run(service, 1, device_id="a")
        await run(service, 1, device_id="b")  # b was never anomalous: no clear for it
        assert [(e["device_id"], e["is_anomaly"]) for e in coreiot.anomalies] == [("a", True)]

    async def test_without_coreiot_the_stage_still_runs(self):
        service = make_service([True, False], None)
        await run(service, 2)
        assert service.anomalies_detected == 1
        assert service.anomaly_results_sent == 0

    async def test_a_coreiot_failure_does_not_break_ingest(self):
        service = make_service([True], FakeCoreIot(fail=True))
        await run(service, 1)  # must not raise
        assert service.anomalies_detected == 1
        assert service.anomaly_results_sent == 0


class TestCoreIotPayload:
    async def test_anomaly_becomes_flat_thingsboard_telemetry(self):
        """ThingsBoard stores one row per scalar key, so the values must be flat."""
        from homepilot_gateway.coreiot.client import CoreIotClient

        client = CoreIotClient(access_token="x")
        captured: dict[str, Any] = {}
        client._publish = lambda topic, payload: captured.update(topic=topic, payload=payload) or True  # type: ignore[method-assign]

        event = AnomalyEvent(
            device_id="d", ts=1234, score=-0.21, is_anomaly=True, severity="critical",
            reason="cảm biến đứng yên",
        ).model_dump(mode="json", by_alias=True)
        assert await client.publish_anomaly(event) is True

        assert captured["topic"] == "v1/devices/me/telemetry"
        assert captured["payload"] == {
            "ts": 1234,
            "values": {
                "anomaly": True,
                "anomaly_score": -0.21,
                "anomaly_reason": "cảm biến đứng yên",
                "anomaly_severity": "critical",
            },
        }


class TestModelExistsOnFirstBoot:
    def test_synthetic_training_writes_a_loadable_model(self, tmp_path):
        from homepilot_ai.anomaly import AnomalyDetector
        from homepilot_ai.anomaly.train import train_synthetic_to

        path = tmp_path / "models" / "auto.joblib"
        meta = train_synthetic_to(path, days=1.0)
        assert path.exists()
        assert "auto" in meta["source"]
        assert AnomalyDetector(model_path=path).ready

    async def test_gateway_trains_a_model_when_none_exists(self, settings, tmp_path):
        from homepilot_gateway.main import create_app

        model = tmp_path / "fresh-clone" / "anomaly_iforest.joblib"
        assert not model.exists()
        app = create_app(
            settings.model_copy(update={"anomaly_enabled": True, "anomaly_model_path": model})
        )
        async with app.router.lifespan_context(app):
            assert model.exists()
            assert app.state.detector is not None and app.state.detector.ready

    async def test_a_broken_model_file_is_not_overwritten(self, settings, tmp_path):
        from homepilot_gateway.main import create_app

        model = tmp_path / "anomaly_iforest.joblib"
        model.write_bytes(b"not a model")
        app = create_app(
            settings.model_copy(update={"anomaly_enabled": True, "anomaly_model_path": model})
        )
        async with app.router.lifespan_context(app):
            assert model.read_bytes() == b"not a model"
            assert not app.state.detector.ready


@pytest.fixture(autouse=True)
def _quiet_logs(caplog):
    caplog.set_level("ERROR")
