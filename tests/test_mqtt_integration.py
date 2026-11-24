"""Integration tests over a real MQTT broker.

Nothing here reaches into gateway internals to fake a state change: every
assertion is the consequence of an actual MQTT round-trip between the virtual
ESP32 and the gateway. That is what makes these tests meaningful as evidence
that real hardware will behave the same way -- the device side of the contract
is exercised, not stubbed.
"""

from __future__ import annotations

import asyncio

import pytest
from conftest import wait_for
from homepilot_contracts import (
    AckStatus,
    CommandAction,
    CommandMessage,
    CommandOrigin,
    PowerState,
    SensorReadings,
    TelemetryMessage,
    encode,
    now_ms,
    topics,
)

pytestmark = pytest.mark.integration


class TestTelemetryIngest:
    async def test_real_device_uptime_is_stored_at_receive_time(self, app):
        before = now_ms()
        msg = TelemetryMessage(
            device_id="real-unsynced-sensor", mode="real", ts=5000,
            readings=SensorReadings(temperature_c=26.5, motion=False),
        )
        app.state.mqtt.publish(topics.telemetry_topic(msg.device_id), encode(msg))
        rec = await wait_for(
            lambda: app.state.registry.get(msg.device_id), what="real sensor telemetry",
        )
        assert before <= rec.last_seen_ts <= now_ms()
        assert rec.online
        # The same normalised timestamp feeds both presence and chart history.
        history = await app.state.db.telemetry_history(device_id=msg.device_id, since_ts=before)
        assert history and history[0]["ts"] == rec.last_seen_ts

    async def test_published_telemetry_reaches_registry_and_database(self, app, virtual_device):
        """Device -> broker -> gateway -> registry + SQLite."""
        msg = virtual_device.tick()
        assert msg is not None

        registry = app.state.registry
        rec = await wait_for(
            lambda: registry.get(virtual_device.device_id),
            what="the gateway to register the device",
        )
        await wait_for(lambda: rec.readings is not None, what="readings to be applied")

        assert rec.online is True
        assert rec.readings.temperature_c == msg.readings.temperature_c

        rows = await app.state.db.telemetry_history(limit=10)
        assert any(r["temperature_c"] == msg.readings.temperature_c for r in rows)

    async def test_malformed_payload_is_dropped_not_crashed(self, app, virtual_device):
        """A corrupt publish must not take the ingest path down."""
        mqtt = app.state.mqtt
        before = mqtt.stats()["decode_errors"]
        mqtt.publish(topics.telemetry_topic("junk-device"), b"{not json", qos=1)
        await wait_for(
            lambda: mqtt.stats()["decode_errors"] > before,
            what="the gateway to count a decode error",
        )
        # And the pipeline still works afterwards.
        virtual_device.tick()
        await wait_for(
            lambda: app.state.registry.get(virtual_device.device_id) is not None,
            what="ingest to keep working after a bad payload",
        )

    async def test_sensor_fault_reported_without_inventing_values(self, app, virtual_device):
        """A failed DHT20 read publishes health=fault and omits the readings."""
        virtual_device.sensor_fault_probability = 1.0
        msg = virtual_device.build_telemetry()
        assert msg.readings.temperature_c is None
        assert msg.health["dht20"].value == "fault"
        assert msg.readings.motion is not None  # the working sensors still report


class TestCommandRoundTrip:
    async def test_command_is_acknowledged_and_state_follows(self, app, virtual_device):
        """Gateway -> device -> ack -> retained state -> registry."""
        result = await app.state.commands.send(
            CommandAction.SET_LIGHT,
            {"state": "on", "color": {"r": 0, "g": 0, "b": 255}, "brightness": 80},
            device_id=virtual_device.device_id,
        )
        assert result.acknowledged, f"no ack: {result.error}"
        assert result.status == AckStatus.APPLIED.value
        assert result.latency_ms is not None

        assert virtual_device.light.state is PowerState.ON
        assert virtual_device.light.color.b == 255

        rec = await wait_for(
            lambda: (r := app.state.registry.get(virtual_device.device_id))
            and r.light.state is PowerState.ON and r,
            what="retained device state to reach the registry",
        )
        assert rec.light.color.to_hex() == "#0000ff"
        assert rec.light.brightness == 80

    async def test_ack_is_persisted_against_the_command(self, app, virtual_device):
        result = await app.state.commands.send(
            CommandAction.SET_FAN, {"state": "on", "speed": 60},
            device_id=virtual_device.device_id,
        )
        rows = await app.state.db.recent_commands(limit=20)
        row = next(r for r in rows if r["command_id"] == result.command_id)
        assert row["ack_status"] == "applied"
        assert row["issued_by"] == CommandOrigin.USER.value
        assert row["action"] == "set_fan"

    async def test_duplicate_command_id_is_not_re_applied(self, app, virtual_device):
        """QoS 1 is at-least-once: a redelivered command must not act twice."""
        await app.state.commands.send(
            CommandAction.SET_FAN, {"state": "off"}, device_id=virtual_device.device_id
        )
        before = virtual_device.commands_handled

        cmd = CommandMessage(
            device_id=virtual_device.device_id,
            action=CommandAction.SET_FAN,
            params={"state": "on", "speed": 50},
        )
        first = await app.state.commands.dispatch(cmd)
        assert first.status == AckStatus.APPLIED.value
        assert virtual_device.fan.state is PowerState.ON

        # Replay the exact same command_id, as a broker redelivery would.
        virtual_device.fan = type(virtual_device.fan)(state=PowerState.OFF, speed=0)
        app.state.mqtt.publish(topics.command_topic(virtual_device.device_id), cmd, qos=1)
        await wait_for(
            lambda: virtual_device.duplicates_rejected > 0,
            what="the device to reject the duplicate",
        )
        assert virtual_device.commands_handled == before + 1
        assert virtual_device.fan.state is PowerState.OFF, "duplicate must not re-apply"

    async def test_expired_command_is_rejected(self, app, virtual_device):
        from homepilot_contracts import now_ms

        cmd = CommandMessage(
            device_id=virtual_device.device_id, action=CommandAction.SET_FAN,
            params={"state": "on"}, expires_at=now_ms() - 5_000,
        )
        result = await app.state.commands.dispatch(cmd)
        assert result.status == AckStatus.REJECTED.value
        assert "expired" in (result.error or "")

    async def test_invalid_params_rejected_before_publish(self, app, virtual_device):
        """Validation happens at the gateway, not on the constrained device."""
        from homepilot_gateway.services.commands import CommandError

        with pytest.raises(CommandError, match="invalid params"):
            await app.state.commands.send(
                CommandAction.SET_LIGHT, {"state": "sideways"},
                device_id=virtual_device.device_id,
            )

    async def test_command_to_absent_device_times_out_honestly(self, app):
        """No device answers -> the result says 'timeout', not success."""
        result = await app.state.commands.send(
            CommandAction.SET_FAN, {"state": "on"},
            device_id="device-that-does-not-exist", timeout_s=1.5,
        )
        assert result.status == "timeout"
        assert result.acknowledged is False
        assert result.ok is False
        assert "acknowledgement" in (result.error or "")


class TestPresence:
    async def test_online_status_is_published_on_connect(self, app, virtual_device):
        rec = await wait_for(
            lambda: (r := app.state.registry.get(virtual_device.device_id)) and r.online and r,
            what="the device to be seen online",
        )
        assert rec.ip == "127.0.0.1"

    async def test_last_will_marks_device_offline_on_ungraceful_drop(self, app, virtual_device):
        """A yanked power cable must show as offline, not as 'still fine'."""
        await wait_for(
            lambda: (r := app.state.registry.get(virtual_device.device_id)) and r.online,
            what="device online",
        )
        # Close the socket without sending DISCONNECT, so the broker fires the LWT.
        virtual_device._client.loop_stop()
        virtual_device._client._sock_close()

        rec = await wait_for(
            lambda: (r := app.state.registry.get(virtual_device.device_id)) and not r.online and r,
            timeout=20.0,
            what="the Last-Will to mark the device offline",
        )
        assert rec.online is False

        events = await app.state.db.recent_events(limit=50)
        assert any(
            e["type"] == "device_presence" and "offline" in e["message"] for e in events
        ), "the offline transition should be recorded in the event log"


class TestRetainedState:
    async def test_late_subscriber_receives_retained_state(self, app, virtual_device, mqtt_broker):
        """A gateway restart must recover current state without waiting for a change."""
        await app.state.commands.send(
            CommandAction.SET_LIGHT, {"state": "on", "color": {"r": 255, "g": 0, "b": 0}},
            device_id=virtual_device.device_id,
        )
        await asyncio.sleep(0.3)

        import paho.mqtt.client as mqtt_lib

        received: list[bytes] = []
        late = mqtt_lib.Client(mqtt_lib.CallbackAPIVersion.VERSION2, client_id="late-joiner")
        late.on_message = lambda c, u, m: received.append(m.payload)
        late.connect(mqtt_broker.host, mqtt_broker.port, 30)
        late.loop_start()
        late.subscribe(topics.state_topic(virtual_device.device_id), qos=1)
        try:
            await wait_for(lambda: received, timeout=8.0, what="a retained state message")
        finally:
            late.loop_stop()
            late.disconnect()

        from homepilot_contracts import DeviceStateMessage, decode_as

        state = decode_as(received[0], DeviceStateMessage)
        assert state.light.state is PowerState.ON
        assert state.light.color.r == 255
