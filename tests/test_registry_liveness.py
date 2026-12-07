"""How the gateway decides a device is gone.

The contract gets liveness from a retained ``status`` plus the broker's Last
Will, and the registry adds a timeout sweep on top for the case where a device
vanishes so abruptly that the LWT never fires. The two disagreed about one
kind of device, and this file pins down the resolution.

A controller node publishes on connect and then only when it is commanded. Its
silence carries no information, so sweeping it on a timer marked a healthy,
MQTT-connected board offline a few minutes after the last command -- which is
how this was found, with the board answering HTTP and acking commands while the
dashboard showed it offline. A sensor node publishes every few seconds, so its
silence does carry information and the sweep still applies to it.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from homepilot_contracts import (
    AckMessage,
    AckStatus,
    CommandAction,
    CommandMessage,
    CommandOrigin,
    DeviceRole,
    SensorReadings,
    StatusMessage,
    TelemetryMessage,
    now_ms,
)
from homepilot_gateway.bus import EventBus
from homepilot_gateway.registry import DeviceRegistry
from homepilot_gateway.services.commands import CommandService

GRACE_S = 90
PAST = GRACE_S * 1000 + 5_000


def _controller(reg: DeviceRegistry, device_id: str = "ctrl-1") -> Any:
    """A controller as the gateway first learns of one: a retained status."""
    reg.apply_status(
        StatusMessage(device_id=device_id, online=True, role=DeviceRole.CONTROLLER_NODE)
    )
    return reg.get(device_id)


def _sensor(reg: DeviceRegistry, device_id: str = "sensor-1") -> Any:
    reg.apply_telemetry(
        TelemetryMessage(
            device_id=device_id,
            role=DeviceRole.SENSOR_NODE,
            readings=SensorReadings(temperature_c=25.0),
        )
    )
    return reg.get(device_id)


class TestSweepOnlyJudgesChattyDevices:
    def test_silent_controller_survives_the_sweep(self) -> None:
        reg = DeviceRegistry(offline_after_s=GRACE_S)
        rec = _controller(reg)
        assert rec.online is True

        changed = reg.sweep_offline(now=now_ms() + PAST)

        assert changed == []
        assert rec.online is True, (
            "a controller publishes only when commanded; its silence is not evidence"
        )

    def test_silent_sensor_is_swept(self) -> None:
        reg = DeviceRegistry(offline_after_s=GRACE_S)
        rec = _sensor(reg)
        assert rec.online is True

        changed = reg.sweep_offline(now=now_ms() + PAST)

        assert [r.device_id for r in changed] == ["sensor-1"]
        assert rec.online is False

    def test_a_controller_that_also_publishes_telemetry_is_swept(self) -> None:
        """The rule is about observed behaviour, not about the role label."""
        reg = DeviceRegistry(offline_after_s=GRACE_S)
        reg.apply_status(
            StatusMessage(device_id="ctrl-1", online=True, role=DeviceRole.CONTROLLER_NODE)
        )
        reg.apply_telemetry(
            TelemetryMessage(
                device_id="ctrl-1",
                role=DeviceRole.CONTROLLER_NODE,
                readings=SensorReadings(temperature_c=25.0),
            )
        )

        changed = reg.sweep_offline(now=now_ms() + PAST)

        assert [r.device_id for r in changed] == ["ctrl-1"]

    def test_sweep_leaves_an_already_offline_device_alone(self) -> None:
        reg = DeviceRegistry(offline_after_s=GRACE_S)
        rec = _sensor(reg)
        reg.sweep_offline(now=now_ms() + PAST)
        assert rec.online is False

        assert reg.sweep_offline(now=now_ms() + PAST) == [], "no repeated state change"


class TestUnansweredCommandIsTheSignal:
    def test_mark_unresponsive_takes_a_controller_offline(self) -> None:
        reg = DeviceRegistry(offline_after_s=GRACE_S)
        rec = _controller(reg)

        assert reg.mark_unresponsive("ctrl-1") is rec
        assert rec.online is False

    def test_an_ack_brings_it_back(self) -> None:
        reg = DeviceRegistry(offline_after_s=GRACE_S)
        rec = _controller(reg)
        reg.mark_unresponsive("ctrl-1")

        reg.apply_ack(
            AckMessage(device_id="ctrl-1", command_id="c" * 32, status=AckStatus.APPLIED)
        )

        assert rec.online is True

    def test_marking_is_idempotent_and_safe_for_unknown_ids(self) -> None:
        reg = DeviceRegistry(offline_after_s=GRACE_S)
        _controller(reg)

        assert reg.mark_unresponsive("ctrl-1") is not None
        assert reg.mark_unresponsive("ctrl-1") is None, "already offline, no second change"
        assert reg.mark_unresponsive("never-heard-of-it") is None


class _FakeMqtt:
    def publish(self, *_a: Any, **_k: Any) -> bool:
        return True


class _FakeDb:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    async def record_command(self, *_a: Any, **_k: Any) -> None:
        return None

    async def record_ack(self, *_a: Any, **_k: Any) -> None:
        return None

    async def add_event(self, _ts: int, kind: str, text: str, **_k: Any) -> None:
        self.events.append((kind, text))


@pytest.mark.asyncio
async def test_command_timeout_marks_the_device_offline() -> None:
    """The end the user sees: a command no one answers updates the registry.

    Without this the dashboard kept showing a dead controller as online until
    something else happened to arrive, because a controller sends nothing of
    its own accord.
    """
    reg = DeviceRegistry(offline_after_s=GRACE_S)
    rec = _controller(reg)
    db = _FakeDb()
    svc = CommandService(
        mqtt=_FakeMqtt(),
        registry=reg,
        db=db,
        bus=EventBus(),
        default_device_id="ctrl-1",
        timeout_s=0.05,
    )

    result = await svc.dispatch(
        CommandMessage(
            device_id="ctrl-1",
            action=CommandAction.SET_FAN,
            params={"state": "on"},
            issued_by=CommandOrigin.USER,
        )
    )

    assert result.status == "timeout"
    assert rec.online is False
    assert any(kind == "command_timeout" for kind, _ in db.events)


@pytest.mark.asyncio
async def test_a_device_that_answers_stays_online() -> None:
    reg = DeviceRegistry(offline_after_s=GRACE_S)
    rec = _controller(reg)
    svc = CommandService(
        mqtt=_FakeMqtt(),
        registry=reg,
        db=_FakeDb(),
        bus=EventBus(),
        default_device_id="ctrl-1",
        timeout_s=2.0,
    )
    msg = CommandMessage(
        device_id="ctrl-1",
        action=CommandAction.SET_FAN,
        params={"state": "on"},
        issued_by=CommandOrigin.USER,
    )

    async def answer() -> None:
        await asyncio.sleep(0.05)
        await svc.handle_ack(
            AckMessage(
                device_id="ctrl-1", command_id=msg.command_id, status=AckStatus.APPLIED
            )
        )

    task = asyncio.create_task(answer())
    result = await svc.dispatch(msg)
    await task

    assert result.status == "applied"
    assert rec.online is True


# --------------------------------------------------------------------------- #
# A stale Last Will after a reboot
# --------------------------------------------------------------------------- #
# A node that reboots never sends DISCONNECT. It is back and has said "online"
# before the broker gives up on its old session, and the old session's will --
# built by the image that was running then -- arrives afterwards. Found after
# an OTA update: the board was running 1.1 and answering, the dashboard said
# offline, firmware 1.0.


def _will(device_id: str, ts: int, firmware: str = "1.0") -> StatusMessage:
    return StatusMessage(
        device_id=device_id, ts=ts, online=False, role=DeviceRole.CONTROLLER_NODE,
        firmware=firmware, reason="connection lost",
    )


def _online(device_id: str, ts: int, firmware: str = "1.1") -> StatusMessage:
    return StatusMessage(
        device_id=device_id, ts=ts, online=True, role=DeviceRole.CONTROLLER_NODE,
        firmware=firmware, reason="boot", ip="10.0.0.5",
    )


def test_will_from_the_previous_session_is_recognised() -> None:
    reg = DeviceRegistry(offline_after_s=GRACE_S)
    t = now_ms()
    reg.apply_status(_online("ctrl-1", t - 600_000, firmware="1.0"))
    reg.apply_status(_online("ctrl-1", t))  # rebooted into 1.1
    assert reg.is_stale_will(_will("ctrl-1", t + 30_000))


def test_will_long_after_online_is_believed() -> None:
    reg = DeviceRegistry(offline_after_s=GRACE_S)
    t = now_ms()
    reg.apply_status(_online("ctrl-1", t))
    will = _will("ctrl-1", t + 10 * 60_000, firmware="1.1")
    assert not reg.is_stale_will(will)
    rec = reg.apply_status(will)
    assert rec.online is False


def test_offline_with_another_reason_is_never_treated_as_a_will() -> None:
    reg = DeviceRegistry(offline_after_s=GRACE_S)
    t = now_ms()
    reg.apply_status(_online("ctrl-1", t))
    clean = StatusMessage(
        device_id="ctrl-1", ts=t + 1_000, online=False,
        role=DeviceRole.CONTROLLER_NODE, reason="shutdown",
    )
    assert not reg.is_stale_will(clean)


def test_offline_status_does_not_roll_the_firmware_back() -> None:
    reg = DeviceRegistry(offline_after_s=GRACE_S)
    t = now_ms()
    reg.apply_status(_online("ctrl-1", t))
    rec = reg.apply_status(_will("ctrl-1", t + 10 * 60_000, firmware="1.0"))
    assert rec.firmware == "1.1"
    assert rec.ip == "10.0.0.5"


def test_retained_will_still_tells_a_fresh_gateway_the_firmware() -> None:
    """Started after the node, the gateway may find only the retained will."""
    reg = DeviceRegistry(offline_after_s=GRACE_S)
    rec = reg.apply_status(_will("sensor-1", now_ms(), firmware="sensor-0.4.0"))
    assert rec.firmware == "sensor-0.4.0"


def test_status_handler_ignores_the_stale_will() -> None:
    """Nothing downstream sees it: no offline flag, no CoreIOT disconnect."""
    from homepilot_gateway.services.telemetry import TelemetryService

    class Sink:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def device_disconnect(self, device_id: str) -> None:
            self.calls.append(device_id)

    reg = DeviceRegistry(offline_after_s=GRACE_S)
    sink = Sink()
    svc = TelemetryService(
        registry=reg, db=None, bus=EventBus(), mqtt=None, coreiot=sink,  # type: ignore[arg-type]
    )

    t = now_ms()
    reg.apply_status(_online("ctrl-1", t))
    asyncio.run(svc.handle_status(_will("ctrl-1", t + 20_000)))

    rec = reg.get("ctrl-1")
    assert rec.online is True
    assert rec.firmware == "1.1"
    assert sink.calls == []


def test_a_will_found_on_startup_makes_the_gateway_ask_the_controller() -> None:
    """The retained will may be all a freshly started gateway finds."""
    from homepilot_gateway.services.telemetry import TelemetryService

    class Commands:
        def __init__(self) -> None:
            self.sent: list[tuple[str, str | None]] = []

        async def send(self, action: str, params: Any = None, *, device_id: str | None = None,
                       issued_by: Any = None, **_: Any) -> Any:
            self.sent.append((action, device_id))
            return type("Result", (), {"acknowledged": True})()

    async def run() -> list[tuple[str, str | None]]:
        commands = Commands()
        svc = TelemetryService(
            registry=DeviceRegistry(offline_after_s=GRACE_S), db=None,  # type: ignore[arg-type]
            bus=EventBus(), mqtt=None, commands=commands,  # type: ignore[arg-type]
        )
        await svc.handle_status(_will("ctrl-1", now_ms()))
        await asyncio.sleep(0)
        return commands.sent

    assert asyncio.run(run()) == [("request_state", "ctrl-1")]


def test_a_sensor_will_is_not_questioned() -> None:
    """A sensor node takes no commands; its telemetry is its liveness."""
    from homepilot_gateway.services.telemetry import TelemetryService

    class Commands:
        sent = 0

        async def send(self, *a: Any, **k: Any) -> Any:
            Commands.sent += 1

    async def run() -> None:
        svc = TelemetryService(
            registry=DeviceRegistry(offline_after_s=GRACE_S), db=None,  # type: ignore[arg-type]
            bus=EventBus(), mqtt=None, commands=Commands(),  # type: ignore[arg-type]
        )
        will = StatusMessage(device_id="sensor-1", online=False, role=DeviceRole.SENSOR_NODE,
                             reason="connection lost")
        await svc.handle_status(will)
        await asyncio.sleep(0)

    asyncio.run(run())
    assert Commands.sent == 0
