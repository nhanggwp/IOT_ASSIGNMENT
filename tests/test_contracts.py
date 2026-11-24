"""Contract-level tests: payload shapes, validation and de-duplication.

These guard the one thing both the Python stack and the C++ firmware depend
on. A change that breaks a test here breaks the wire format.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from homepilot_contracts import (
    RGB,
    AckMessage,
    AckStatus,
    CommandAction,
    CommandDeduper,
    CommandMessage,
    ContractError,
    DeviceStateMessage,
    FanState,
    LightState,
    PowerState,
    SensorReadings,
    StatusMessage,
    TelemetryMessage,
    decode,
    decode_as,
    encode,
    now_ms,
    topics,
)


class TestEnvelope:
    @pytest.mark.parametrize("constant,model", [
        ("SCHEMA_TELEMETRY", TelemetryMessage),
        ("SCHEMA_COMMAND", CommandMessage),
        ("SCHEMA_ACK", AckMessage),
        ("SCHEMA_STATE", DeviceStateMessage),
        ("SCHEMA_STATUS", StatusMessage),
    ])
    def test_firmware_schema_matches_gateway(self, constant, model):
        header = (Path(__file__).parents[1] / "firmware/shared/homepilot_protocol.h").read_text()
        value = re.search(rf'{constant}\s*=\s*"([^"]+)"', header)
        assert value is not None
        assert value.group(1) == model.model_fields["schema_"].default

    def test_wire_field_is_schema_not_schema_underscore(self):
        """The JSON key must be 'schema'; firmware parses that exact name."""
        msg = TelemetryMessage(device_id="d1", readings=SensorReadings(temperature_c=25.0))
        raw = encode(msg).decode()
        assert '"schema":"homepilot.telemetry.v1"' in raw
        assert "schema_" not in raw

    @pytest.mark.parametrize("bad", ["a/b", "a+b", "a#b", "has space", ""])
    def test_device_id_cannot_break_out_of_its_topic(self, bad):
        with pytest.raises(ValueError):
            TelemetryMessage(device_id=bad, readings=SensorReadings(motion=True))

    def test_timestamps_are_epoch_milliseconds(self):
        msg = TelemetryMessage(device_id="d1", readings=SensorReadings(motion=False))
        assert abs(msg.ts - now_ms()) < 2000
        assert msg.ts > 1_600_000_000_000  # ms, not seconds


class TestTelemetry:
    def test_round_trip_preserves_values(self):
        original = TelemetryMessage(
            device_id="sensor-1",
            readings=SensorReadings(
                temperature_c=29.4, humidity_pct=61.2, light_raw=1800,
                light_lux_est=210.5, motion=True,
            ),
        )
        back = decode_as(encode(original), TelemetryMessage)
        assert back.readings == original.readings
        assert back.device_id == original.device_id

    def test_partial_readings_allowed_when_one_sensor_fails(self):
        msg = TelemetryMessage(device_id="s", readings=SensorReadings(motion=True))
        assert msg.readings.temperature_c is None

    def test_empty_readings_rejected(self):
        with pytest.raises(ValueError, match="at least one reading"):
            SensorReadings()

    @pytest.mark.parametrize("field,value", [("temperature_c", 500.0), ("humidity_pct", 150.0),
                                             ("light_raw", 70000)])
    def test_out_of_range_rejected(self, field, value):
        with pytest.raises(ValueError):
            SensorReadings(**{field: value})


class TestCommands:
    def test_typed_params_validate_per_action(self):
        cmd = CommandMessage(
            device_id="d", action=CommandAction.SET_LIGHT,
            params={"state": "on", "color": {"r": 0, "g": 0, "b": 255}},
        )
        params = cmd.typed_params()
        assert params.state is PowerState.ON
        assert params.color.b == 255

    def test_wrong_params_for_action_are_rejected(self):
        cmd = CommandMessage(device_id="d", action=CommandAction.SET_FAN, params={"state": "maybe"})
        with pytest.raises(ValueError):
            cmd.typed_params()

    def test_unknown_param_rejected_rather_than_silently_dropped(self):
        cmd = CommandMessage(
            device_id="d", action=CommandAction.SET_FAN, params={"state": "on", "rmp": 9000}
        )
        with pytest.raises(ValueError):
            cmd.typed_params()

    def test_expiry(self):
        past = CommandMessage(device_id="d", action=CommandAction.IDENTIFY,
                              expires_at=now_ms() - 1000)
        future = CommandMessage(device_id="d", action=CommandAction.IDENTIFY,
                                expires_at=now_ms() + 60_000)
        assert past.is_expired()
        assert not future.is_expired()
        assert not CommandMessage(device_id="d", action=CommandAction.IDENTIFY).is_expired()

    def test_each_command_gets_a_unique_id(self):
        ids = {CommandMessage(device_id="d", action=CommandAction.IDENTIFY).command_id
               for _ in range(100)}
        assert len(ids) == 100


class TestAck:
    def test_failure_status_requires_a_reason(self):
        for status in (AckStatus.REJECTED, AckStatus.ERROR):
            with pytest.raises(ValueError, match="requires a non-empty 'error'"):
                AckMessage(device_id="d", command_id="c", status=status)

    def test_success_needs_no_reason(self):
        assert AckMessage(device_id="d", command_id="c", status=AckStatus.APPLIED).error is None


class TestStateNormalisation:
    def test_fan_on_at_zero_speed_is_normalised(self):
        """A device must never receive 'on at 0%', which is contradictory."""
        assert FanState(state=PowerState.ON, speed=0).speed == 100

    def test_fan_off_forces_zero_speed(self):
        assert FanState(state=PowerState.OFF, speed=80).speed == 0

    def test_lcd_lines_bounded_to_display_width(self):
        from homepilot_contracts import LcdState

        with pytest.raises(ValueError):
            LcdState(line1="x" * 17)


class TestRGB:
    @pytest.mark.parametrize("value,expected", [
        ("#ff0000", (255, 0, 0)), ("00ff00", (0, 255, 0)),
        ("#00f", (0, 0, 255)), ("#0F0", (0, 255, 0)),
    ])
    def test_from_hex(self, value, expected):
        rgb = RGB.from_hex(value)
        assert (rgb.r, rgb.g, rgb.b) == expected

    @pytest.mark.parametrize("bad", ["#gggggg", "12345", "", "#1234567"])
    def test_invalid_hex_rejected(self, bad):
        with pytest.raises(ValueError):
            RGB.from_hex(bad)

    def test_hex_round_trip(self):
        assert RGB.from_hex("#4f18e9").to_hex() == "#4f18e9"

    def test_channels_bounded(self):
        with pytest.raises(ValueError):
            RGB(r=256, g=0, b=0)


class TestCodec:
    def test_decode_dispatches_on_schema(self):
        for msg in (
            TelemetryMessage(device_id="d", readings=SensorReadings(motion=True)),
            CommandMessage(device_id="d", action=CommandAction.IDENTIFY),
            AckMessage(device_id="d", command_id="c", status=AckStatus.APPLIED),
            DeviceStateMessage(device_id="d"),
            StatusMessage(device_id="d", online=True),
        ):
            assert type(decode(encode(msg))) is type(msg)

    @pytest.mark.parametrize("payload,match", [
        (b"not json", "not valid JSON"),
        (b'{"no":"schema"}', "missing the required 'schema'"),
        (b'{"schema":"homepilot.unknown.v9"}', "unknown schema"),
        (b'[1,2,3]', "must be a JSON object"),
    ])
    def test_bad_payloads_raise_contract_error(self, payload, match):
        with pytest.raises(ContractError, match=match):
            decode(payload)

    def test_none_fields_are_omitted_to_save_bytes(self):
        """ESP32 RAM and MQTT payload size both matter."""
        raw = encode(TelemetryMessage(device_id="d", readings=SensorReadings(motion=True))).decode()
        assert "temperature_c" not in raw


class TestTopics:
    def test_targeted_and_broadcast_forms(self):
        assert topics.command_topic("abc") == "homepilot/devices/abc/command"
        assert topics.command_topic(None) == "homepilot/devices/command"

    def test_device_id_extraction(self):
        assert topics.device_id_from_topic("homepilot/devices/x1/state") == "x1"
        assert topics.device_id_from_topic("homepilot/devices/state") is None

    def test_state_and_status_are_retained(self):
        assert topics.should_retain(topics.state_topic("d"))
        assert topics.should_retain(topics.status_topic("d"))
        assert not topics.should_retain(topics.telemetry_topic("d"))
        assert not topics.should_retain(topics.command_topic("d"))

    def test_gateway_subscribes_to_both_flat_and_targeted(self):
        filters = {t for t, _ in topics.GATEWAY_SUBSCRIPTIONS}
        assert topics.SENSOR_TELEMETRY in filters
        assert topics.SUB_SENSOR_TELEMETRY in filters
        assert all(qos == 1 for _, qos in topics.GATEWAY_SUBSCRIPTIONS)


class TestDeduper:
    def test_first_sighting_is_not_a_duplicate(self):
        d = CommandDeduper(capacity=4)
        assert d.seen("a") is False
        assert d.seen("a") is True

    def test_capacity_is_bounded_like_the_firmware_ring(self):
        d = CommandDeduper(capacity=3)
        for i in range(10):
            d.seen(f"id-{i}")
        assert len(d) == 3
        assert d.seen("id-9") is True
        assert d.seen("id-0") is False  # long evicted

    def test_repeat_refreshes_recency(self):
        d = CommandDeduper(capacity=2)
        d.seen("a"); d.seen("b"); d.seen("a")   # 'a' is now most recent
        d.seen("c")                              # evicts 'b', not 'a'
        assert d.seen("a") is True
        assert d.seen("b") is False

    def test_invalid_capacity(self):
        with pytest.raises(ValueError):
            CommandDeduper(capacity=0)
