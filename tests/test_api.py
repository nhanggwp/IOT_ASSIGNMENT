"""REST API tests against the real app (ASGI transport, live broker)."""

from __future__ import annotations

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration


class TestSystem:
    async def test_health_reports_ok_when_broker_is_up(self, client):
        r = await client.get("/api/system/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        assert body["mock_mode"] is True
        assert body["mqtt"]["connected"] is True
        assert "llm" in body["services"]

    async def test_mode_endpoint_labels_simulation(self, client):
        body = (await client.get("/api/system/mode")).json()
        assert body["mock_mode"] is True
        assert body["label"] == "SIMULATION"

    async def test_config_never_echoes_secrets(self, client):
        body = (await client.get("/api/system/config")).json()
        text = str(body)
        assert "api_key_configured" in str(body["llm"])
        assert "sk-" not in text, "an API key must never be returned over HTTP"
        assert "token_configured" in str(body["coreiot"])

    async def test_root_banner(self, client):
        body = (await client.get("/")).json()
        assert body["version"]
        assert body["websocket"] == "/ws"


class TestDeviceEndpoints:
    async def test_list_devices(self, client, virtual_device, app):
        virtual_device.tick()
        await wait_for(lambda: app.state.registry.get(virtual_device.device_id), what="device seen")
        body = (await client.get("/api/devices")).json()
        assert body["count"] >= 1
        assert any(d["device_id"] == virtual_device.device_id for d in body["devices"])

    async def test_unknown_device_404(self, client):
        assert (await client.get("/api/devices/nope")).status_code == 404

    async def test_light_on_returns_200_when_acknowledged(self, client, virtual_device):
        r = await client.post(
            "/api/devices/light",
            json={"state": "on", "color": "#00ff00", "brightness": 70,
                  "device_id": virtual_device.device_id},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True
        assert body["acknowledged"] is True
        assert virtual_device.light.color.g == 255

    async def test_vietnamese_colour_name_accepted(self, client, virtual_device):
        r = await client.post(
            "/api/devices/light",
            json={"state": "on", "color": "xanh lá", "device_id": virtual_device.device_id},
        )
        assert r.status_code == 200
        assert (virtual_device.light.color.r, virtual_device.light.color.g,
                virtual_device.light.color.b) == (0, 255, 0)

    async def test_unknown_colour_is_422(self, client, virtual_device):
        r = await client.post(
            "/api/devices/light",
            json={"state": "on", "color": "chartreuse-ish", "device_id": virtual_device.device_id},
        )
        assert r.status_code == 422
        assert "colour" in r.json()["detail"]

    async def test_unacknowledged_command_returns_202_not_200(self, client):
        """The dashboard must be able to tell 'done' from 'nobody answered'."""
        r = await client.post(
            "/api/devices/fan", json={"state": "on", "device_id": "ghost-device"}
        )
        assert r.status_code == 202
        body = r.json()
        assert body["ok"] is False
        assert body["acknowledged"] is False
        assert body["status"] == "timeout"

    async def test_fan_speed_bounds_enforced(self, client, virtual_device):
        r = await client.post(
            "/api/devices/fan",
            json={"state": "on", "speed": 500, "device_id": virtual_device.device_id},
        )
        assert r.status_code == 422

    async def test_lcd_line_length_enforced(self, client, virtual_device):
        r = await client.post(
            "/api/devices/lcd",
            json={"line1": "x" * 20, "device_id": virtual_device.device_id},
        )
        assert r.status_code == 422

    async def test_command_history_records_the_audit_trail(self, client, virtual_device):
        await client.post(
            "/api/devices/fan", json={"state": "off", "device_id": virtual_device.device_id}
        )
        body = (await client.get("/api/devices/history/commands?limit=10")).json()
        assert body["count"] >= 1
        assert body["commands"][0]["action"] in ("set_fan", "set_light", "set_lcd")


class TestTelemetryEndpoints:
    async def test_latest_404_before_any_data(self, client):
        assert (await client.get("/api/telemetry/latest")).status_code == 404

    async def test_latest_and_history_after_ingest(self, client, virtual_device, app):
        for _ in range(3):
            virtual_device.tick()
        await wait_for(
            lambda: app.state.telemetry.samples_ingested >= 3, what="3 samples ingested"
        )
        latest = (await client.get("/api/telemetry/latest")).json()
        assert latest["source"] == "live"
        assert "temperature_c" in latest["readings"]

        hist = (await client.get("/api/telemetry/history?hours=1&limit=100")).json()
        assert hist["count"] >= 3
        assert hist["points"][0]["ts"] <= hist["points"][-1]["ts"], "history must be chronological"

    async def test_stats_endpoint(self, client, virtual_device, app):
        virtual_device.tick()
        await wait_for(lambda: app.state.telemetry.samples_ingested >= 1, what="a sample")
        body = (await client.get("/api/telemetry/stats")).json()
        assert body["samples_ingested"] >= 1
        assert "detector" in body


class TestAutomationEndpoints:
    async def test_schema_is_self_describing(self, client):
        body = (await client.get("/api/automations/schema")).json()
        assert "temperature_c" in body["metrics"]
        assert ">" in body["operators"]
        assert "set_fan" in body["actions"]

    async def test_validate_accepts_a_good_rule(self, client):
        r = await client.post(
            "/api/automations/validate",
            json={
                "condition": {"metric": "temperature_c", "op": ">", "value": 30},
                "action": {"action": "set_fan", "params": {"state": "on"}},
            },
        )
        body = r.json()
        assert body["valid"] is True
        assert "nhiệt độ trên 30°C" in body["human"]
        assert "bật quạt" in body["human"]

    async def test_validate_rejects_unknown_metric_with_guidance(self, client):
        body = (
            await client.post(
                "/api/automations/validate",
                json={
                    "condition": {"metric": "pressure_hpa", "op": ">", "value": 1000},
                    "action": {"action": "set_fan", "params": {"state": "on"}},
                },
            )
        ).json()
        assert body["valid"] is False
        assert "unknown metric" in body["error"]
        assert "temperature_c" in body["error"], "the error should list valid metrics"

    async def test_crud_lifecycle(self, client):
        created = (
            await client.post(
                "/api/automations",
                json={
                    "name": "Nóng thì bật quạt",
                    "condition": {"metric": "temperature_c", "op": ">", "value": 30},
                    "action": {"action": "set_fan", "params": {"state": "on"}},
                },
            )
        ).json()
        rule_id = created["id"]

        listed = (await client.get("/api/automations")).json()
        assert any(a["id"] == rule_id for a in listed["automations"])

        assert (await client.patch(f"/api/automations/{rule_id}", json={"enabled": False})).status_code == 200
        assert (await client.get(f"/api/automations/{rule_id}")).json()["enabled"] is False

        assert (await client.delete(f"/api/automations/{rule_id}")).status_code == 200
        assert (await client.get(f"/api/automations/{rule_id}")).status_code == 404

    async def test_rule_with_disallowed_action_is_rejected(self, client):
        """A rule must not be able to reboot devices."""
        r = await client.post(
            "/api/automations",
            json={
                "condition": {"metric": "motion", "op": "==", "value": True},
                "action": {"action": "reboot", "params": {}},
            },
        )
        assert r.status_code == 422
        assert "not permitted" in r.json()["detail"]


class TestAiEndpointsWithoutKey:
    async def test_status_reports_unconfigured(self, client):
        body = (await client.get("/api/ai/status")).json()
        assert body["configured"] is False
        assert "DEEPSEEK_API_KEY" in body["hint"]

    async def test_chat_returns_503_with_a_useful_message(self, client):
        r = await client.post("/api/ai/chat", json={"message": "bật đèn"})
        assert r.status_code == 503
        assert "DEEPSEEK_API_KEY" in r.json()["detail"]

    async def test_tool_specs_are_exposed_even_without_a_key(self, client):
        body = (await client.get("/api/ai/tools")).json()
        names = {t["function"]["name"] for t in body["tools"]}
        assert {"get_temperature", "set_light", "set_fan", "create_automation"} <= names
