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
