"""CoreIOT (ThingsBoard) integration tests.

IMPORTANT SCOPE NOTE. These tests cover the gateway's *side* of the
integration: the RPC method table, parameter coercion for the several shapes a
ThingsBoard widget can send, the telemetry/attribute payload shapes, and the
refusal to invent behaviour for unknown methods.

They do NOT prove the integration works against a live CoreIOT tenant. No
connection to app.coreiot.io is made here. ``CoreIotClient.is_verified``
remains False until a real connection succeeds, and docs/COREIOT_SETUP.md
records what still needs checking by hand with real credentials.
"""

from __future__ import annotations

import pytest
from conftest import wait_for
from homepilot_contracts import CommandOrigin, PowerState
from homepilot_gateway.coreiot.bridge import CoreIotBridge
from homepilot_gateway.coreiot.client import CoreIotClient

pytestmark = pytest.mark.integration


@pytest.fixture
def bridge(app):
    return CoreIotBridge(
        commands=app.state.commands,
        registry=app.state.registry,
        automation=app.state.automation,
    )


class TestRpcMethodTable:
    async def test_set_light_state_drives_the_device(self, bridge, virtual_device):
        result = await bridge.handle_rpc("setLightState", {"value": True})
        assert result["success"] is True
        assert result["acknowledged"] is True
        assert virtual_device.light.state is PowerState.ON

    async def test_set_light_state_off(self, bridge, virtual_device):
        await bridge.handle_rpc("setLightState", {"value": True})
        result = await bridge.handle_rpc("setLightState", {"value": False})
        assert result["success"] is True
        assert virtual_device.light.state is PowerState.OFF

    async def test_legacy_set_led_state_alias(self, bridge, virtual_device):
        result = await bridge.handle_rpc("setLedState", True)
        assert result["success"] is True
        assert virtual_device.light.state is PowerState.ON

    async def test_set_fan_state(self, bridge, virtual_device):
        result = await bridge.handle_rpc("setFanState", {"value": True})
        assert result["success"] is True
        assert virtual_device.fan.state is PowerState.ON

    async def test_set_light_colour_by_name(self, bridge, virtual_device):
        result = await bridge.handle_rpc("setLightColor", {"color": "xanh lá"})
        assert result["success"] is True
        assert virtual_device.light.color.to_hex() == "#00ff00"

    async def test_set_light_colour_by_hex(self, bridge, virtual_device):
        result = await bridge.handle_rpc("setLightColor", {"color": "#E31665"})
        assert result["success"] is True
        assert virtual_device.light.color.to_hex() == "#e31665"

    async def test_unrecognised_colour_is_refused(self, bridge, virtual_device):
        result = await bridge.handle_rpc("setLightColor", {"color": "sparkle"})
        assert result["success"] is False
        assert "unrecognised" in result["error"]

    async def test_get_value_returns_the_known_state(self, bridge, virtual_device, app):
        await wait_for(
            lambda: app.state.registry.primary_controller() is not None, what="device registration"
        )
        result = await bridge.handle_rpc("getValue", {})
        assert result["success"] is True
        assert "light" in result and "fan" in result
        assert result["online"] is True

    async def test_get_telemetry_returns_latest_readings(self, bridge, virtual_device, app):
        virtual_device.tick()
        await wait_for(lambda: app.state.registry.latest_readings(), what="telemetry")
        result = await bridge.handle_rpc("getTelemetry", {})
        assert result["success"] is True
        assert "temperature_c" in result["readings"]

    async def test_list_automations(self, bridge, virtual_device, app):
        await app.state.automation.create(
            name="test rule",
            condition={"metric": "temperature_c", "op": ">", "value": 30},
            action={"action": "set_fan", "params": {"state": "on"}},
        )
        result = await bridge.handle_rpc("listAutomations", {})
        assert result["success"] is True
        assert len(result["automations"]) == 1

    async def test_unknown_method_is_refused_with_the_supported_list(self, bridge):
        """An unknown widget must not be guessed at -- it must be reported."""
        result = await bridge.handle_rpc("launchMissiles", {"target": "moon"})
        assert result["success"] is False
        assert "unsupported" in result["error"]
        assert "setLightState" in result["supported"]

    async def test_empty_method_is_refused(self, bridge):
        result = await bridge.handle_rpc("", {})
        assert result["success"] is False

    async def test_method_table_is_closed(self, bridge, virtual_device):
        """Nothing outside the documented table may reach a device."""
        for method in ["reboot", "setLcd", "eval", "exec", "deleteAutomation", "__init__"]:
            result = await bridge.handle_rpc(method, {})
            assert result["success"] is False, f"{method} must not be dispatchable"
            assert "unsupported" in result["error"]


class TestParameterCoercion:
    """A ThingsBoard switch widget sends a bare boolean; others wrap it."""

    @pytest.mark.parametrize("params", [
        True, 1, 1.0, "true", "True", "on", "ON", "1", "yes",
        {"value": True}, {"value": "on"}, {"state": True}, {"enabled": 1}, {"on": "true"},
    ])
    async def test_truthy_shapes(self, bridge, virtual_device, params):
        await bridge.handle_rpc("setLightState", {"value": False})
        result = await bridge.handle_rpc("setLightState", params)
        assert result["success"] is True, f"{params!r} should mean ON"
        assert virtual_device.light.state is PowerState.ON, f"{params!r} should mean ON"

    @pytest.mark.parametrize("params", [
        False, 0, 0.0, "false", "off", "OFF", {"value": False}, {"value": "off"}, None,
    ])
    async def test_falsy_shapes(self, bridge, virtual_device, params):
        await bridge.handle_rpc("setLightState", {"value": True})
        result = await bridge.handle_rpc("setLightState", params)
        assert result["success"] is True, f"{params!r} should mean OFF"
        assert virtual_device.light.state is PowerState.OFF, f"{params!r} should mean OFF"


class TestAmbiguousSetValue:
    async def test_set_value_without_a_target_is_refused_not_guessed(self, bridge, virtual_device):
        """A bare setValue could mean either actuator; guessing would be wrong."""
        result = await bridge.handle_rpc("setValue", True)
        assert result["success"] is False
        assert "ambiguous" in result["error"]
        assert "target" in result["error"]
        assert virtual_device.light.state is PowerState.OFF
        assert virtual_device.fan.state is PowerState.OFF

    async def test_set_value_with_a_fan_target(self, bridge, virtual_device):
        result = await bridge.handle_rpc("setValue", {"target": "fan", "value": True})
        assert result["success"] is True
        assert virtual_device.fan.state is PowerState.ON
        assert virtual_device.light.state is PowerState.OFF

    @pytest.mark.parametrize("target", ["light", "led"])
    async def test_set_value_with_a_light_target(self, bridge, virtual_device, target):
        result = await bridge.handle_rpc("setValue", {"target": target, "value": True})
        assert result["success"] is True
        assert virtual_device.light.state is PowerState.ON


class TestHonestyOnFailure:
    async def test_no_device_reports_the_truth(self, bridge):
        """With nothing connected, the RPC must not claim success."""
        result = await bridge.handle_rpc("setLightState", True)
        assert result["success"] is False
        assert result["acknowledged"] is False
        assert result["status"] == "timeout"

    async def test_get_value_with_no_device(self, bridge):
        result = await bridge.handle_rpc("getValue", {})
        assert result["success"] is False
        assert "no device" in result["error"]

    async def test_commands_are_attributed_to_coreiot(self, bridge, virtual_device, app):
        """Provenance matters: the audit log must show where a command came from."""
        await bridge.handle_rpc("setLightState", True)
        commands = await app.state.db.recent_commands(limit=5)
        assert commands
        assert commands[0]["issued_by"] == CommandOrigin.COREIOT.value

    async def test_an_internal_error_never_escapes_to_the_caller(self, app):
        """handle_rpc promises never to raise; a broken service must be caught."""
        class Exploding:
            async def send(self, *a, **k):
                raise RuntimeError("service exploded")

        bad = CoreIotBridge(commands=Exploding(), registry=app.state.registry)
        result = await bad.handle_rpc("setLightState", True)
        assert result["success"] is False
        assert "service exploded" in result["error"]


class TestClientVerificationHonesty:
    """The client must never claim a connection it has not made."""

    def test_is_verified_is_false_before_any_connection(self, app):
        client = CoreIotClient(
            host="app.coreiot.io", port=1883, access_token="not-a-real-token"
        )
        assert client.is_verified is False

    def test_status_discloses_that_it_is_unverified(self, app):
        client = CoreIotClient(host="app.coreiot.io", port=1883, access_token="x")
        status = client.status()
        assert status["verified_against_live_platform"] is False
        assert status["connected"] is False
        assert status["note"], "an unverified integration must carry a caveat"

    def test_unconfigured_settings_report_as_such(self, app):
        """A blank token must not look like a working integration."""
        app.state.settings.coreiot_access_token = ""
        assert app.state.settings.coreiot_configured is False

    async def test_system_endpoint_does_not_claim_verified_integration(self, client):
        r = await client.get("/api/coreiot/status")
        assert r.status_code == 200
        body = r.json()
        assert body["verified_against_live_platform"] is False, \
            "CoreIOT must not report itself verified without a real connection"


class TestThingsBoardPayloadShapes:
    """The payloads the device API expects, per ThingsBoard's documented format."""

    def test_telemetry_payload_is_a_flat_key_value_object(self, app):
        from homepilot_contracts import SensorReadings
        from homepilot_gateway.coreiot.client import telemetry_payload

        payload = telemetry_payload(
            SensorReadings(temperature_c=29.5, humidity_pct=61.0, light_raw=2048, motion=True)
        )
        assert payload == {
            "temperature_c": 29.5, "humidity_pct": 61.0, "light_raw": 2048, "motion": True,
        }
        assert all(not isinstance(v, (dict, list)) for v in payload.values()), \
            "ThingsBoard telemetry values must be scalars"

    def test_telemetry_payload_omits_missing_metrics(self, app):
        from homepilot_contracts import SensorReadings
        from homepilot_gateway.coreiot.client import telemetry_payload

        payload = telemetry_payload(SensorReadings(temperature_c=29.5))
        assert payload == {"temperature_c": 29.5}
        assert "humidity_pct" not in payload


class TestSessionIdentityIsUnique:
    """Two gateways against one broker must not evict each other.

    An MQTT client id names a session. A second connection presenting the same
    id displaces the first, which fires its will; the displaced client
    reconnects and displaces the second in turn. Nothing in either process's
    log names the cause -- each sees only its own reconnects -- while the
    visible symptom is remote: a CoreIOT dashboard switch fails with "Request
    timeout" because the RPC is routed to whichever session has just been
    kicked, and every device flaps offline on the local broker at the same
    time. Both clients therefore publish a stable identity but connect with a
    per-process session id.
    """

    def test_coreiot_sessions_differ_between_processes(self):
        from homepilot_gateway.coreiot.client import CoreIotClient

        first, second = CoreIotClient(), CoreIotClient()
        assert first.session_id != second.session_id
        assert first.client_id == second.client_id

    def test_coreiot_session_is_stable_for_one_client(self):
        from homepilot_gateway.coreiot.client import CoreIotClient

        client = CoreIotClient()
        assert client.session_id == client.session_id
        assert client.status()["session_id"] == client.session_id

    @pytest.mark.asyncio
    async def test_coreiot_session_is_the_id_sent_to_the_broker(self, monkeypatch):
        """The unique id must reach paho, not merely exist on the dataclass."""
        import homepilot_gateway.coreiot.client as module

        seen: dict[str, object] = {}

        class FakeClient:
            def __init__(self, *args, **kwargs):
                seen.update(kwargs)

            def __getattr__(self, name):  # username_pw_set, connect, loop_start
                return lambda *a, **k: None

        monkeypatch.setattr(module.mqtt, "Client", FakeClient)
        client = module.CoreIotClient(access_token="token")
        await client.start(wait_s=0.01)
        assert seen["client_id"] == client.session_id
        assert seen["client_id"] != client.client_id

    def test_local_bridge_sessions_differ_but_identity_does_not(self):
        from homepilot_gateway.mqtt.client import MqttBridge

        first = MqttBridge(host="localhost", port=1883)
        second = MqttBridge(host="localhost", port=1883)
        assert first.session_id != second.session_id
        # The published identity -- what the status topic and the LWT carry --
        # must not drift, or every restart would look like a new gateway.
        assert first.client_id == second.client_id == "homepilot-gateway"
        assert first.stats()["client_id"] == "homepilot-gateway"
        assert first.stats()["session_id"] == first.session_id
