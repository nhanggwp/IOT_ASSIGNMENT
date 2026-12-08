"""DeepSeek agent tests with a mocked provider.

The HTTP layer is replaced by a scripted transport so the full tool-calling
loop -- request shape, tool dispatch, result feedback, round budget, the
confirmation handshake -- is exercised deterministically and offline. No API
key or network access is needed, and the assertions are about *our* behaviour,
not DeepSeek's.
"""

from __future__ import annotations

import json

import httpx
import pytest
from conftest import wait_for
from homepilot_ai.llm import DeepSeekAgent, LLMError, LLMNotConfigured, ToolRegistry
from homepilot_ai.llm.colors import describe, is_ambiguous, parse_color
from homepilot_contracts import PowerState

pytestmark = pytest.mark.integration


# --------------------------------------------------------------------------- #
# A scripted DeepSeek
# --------------------------------------------------------------------------- #
def assistant_text(text: str) -> dict:
    return {
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    }


def assistant_tool_calls(*calls: tuple[str, dict]) -> dict:
    return {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }
                    for i, (name, args) in enumerate(calls)
                ],
            },
            "finish_reason": "tool_calls",
        }],
        "usage": {"total_tokens": 200},
    }


class ScriptedDeepSeek:
    """Returns queued responses and records every request body."""

    def __init__(self, *responses: dict, status: int = 200, body: str | None = None) -> None:
        self.responses = list(responses)
        self.requests: list[dict] = []
        self.status = status
        self.body = body

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(json.loads(request.content))
            if self.body is not None:
                return httpx.Response(self.status, text=self.body)
            if not self.responses:
                return httpx.Response(200, json=assistant_text("Xong."))
            return httpx.Response(self.status, json=self.responses.pop(0))

        return httpx.MockTransport(handler)


@pytest.fixture
def make_agent(app):
    """Build an agent wired to the live gateway services but a scripted LLM."""

    def _build(scripted: ScriptedDeepSeek, **kwargs) -> DeepSeekAgent:
        return DeepSeekAgent(
            api_key="test-key",
            tools=app.state.tool_registry,
            client=httpx.AsyncClient(transport=scripted.transport()),
            **kwargs,
        )

    return _build


# --------------------------------------------------------------------------- #
class TestConfiguration:
    async def test_missing_key_raises_a_clear_error(self, app):
        agent = DeepSeekAgent(api_key="", tools=app.state.tool_registry)
        assert agent.configured is False
        with pytest.raises(LLMNotConfigured, match="DEEPSEEK_API_KEY"):
            await agent.chat("xin chào")

    async def test_tool_specs_are_openai_shaped(self, app):
        specs = app.state.tool_registry.specs()
        assert all(s["type"] == "function" for s in specs)
        names = {s["function"]["name"] for s in specs}
        assert {
            "get_temperature", "get_humidity", "get_light_level", "get_motion_status",
            "get_device_status", "set_light", "set_fan", "set_lcd", "blink_morse",
            "create_automation", "list_automations", "delete_automation",
        } == names
        for s in specs:
            assert "parameters" in s["function"]
            assert s["function"]["parameters"]["type"] == "object"


class TestToolCallingLoop:
    async def test_bat_den_mau_xanh_turns_the_light_on(self, app, virtual_device, make_agent):
        """'Bật đèn màu xanh' -> tool call -> MQTT -> device LED on."""
        scripted = ScriptedDeepSeek(
            assistant_tool_calls(("set_light", {"state": "on", "color": "xanh"})),
            assistant_text("Mình đã bật đèn màu xanh dương cho bạn."),
        )
        reply = await make_agent(scripted).chat("Bật đèn màu xanh.")

        assert len(reply.tool_calls) == 1
        call = reply.tool_calls[0]
        assert call.name == "set_light"
        assert call.result["acknowledged"] is True
        assert virtual_device.light.state is PowerState.ON
        assert virtual_device.light.color.to_hex() == "#0000ff"
        assert "xanh" in reply.text

    async def test_tool_results_are_fed_back_to_the_model(self, app, virtual_device, make_agent):
        scripted = ScriptedDeepSeek(
            assistant_tool_calls(("get_temperature", {})),
            assistant_text("Nhiệt độ hiện tại là 29°C."),
        )
        virtual_device.tick()
        await wait_for(lambda: app.state.registry.latest_readings(), what="telemetry")

        await make_agent(scripted).chat("Nhiệt độ bao nhiêu?")
        second_request = scripted.requests[1]
        roles = [m["role"] for m in second_request["messages"]]
        assert "tool" in roles, "the tool result must be sent back to the model"
        tool_msg = next(m for m in second_request["messages"] if m["role"] == "tool")
        assert "temperature_c" in tool_msg["content"]
        assert tool_msg["tool_call_id"] == "call_0"

    async def test_multi_step_request_runs_several_tools(self, app, virtual_device, make_agent):
        """'Tôi chuẩn bị đi ngủ' -> turn off both actuators in one round."""
        scripted = ScriptedDeepSeek(
            assistant_tool_calls(
                ("set_light", {"state": "off"}),
                ("set_fan", {"state": "off"}),
            ),
            assistant_text("Đã tắt đèn và quạt. Chúc bạn ngủ ngon!"),
        )
        reply = await make_agent(scripted).chat("Tôi chuẩn bị đi ngủ.")
        assert [c.name for c in reply.tool_calls] == ["set_light", "set_fan"]
        assert virtual_device.light.state is PowerState.OFF
        assert virtual_device.fan.state is PowerState.OFF

    async def test_sequential_rounds_are_supported(self, app, virtual_device, make_agent):
        """'Trời nóng quá' -> read the temperature, then decide to act."""
        virtual_device.tick()
        await wait_for(lambda: app.state.registry.latest_readings(), what="telemetry")

        scripted = ScriptedDeepSeek(
            assistant_tool_calls(("get_temperature", {})),
            assistant_tool_calls(("set_fan", {"state": "on", "speed": 80})),
            assistant_text("Nhiệt độ khá cao nên mình đã bật quạt."),
        )
        reply = await make_agent(scripted).chat("Trời nóng quá.")
        assert reply.rounds == 3
        assert [c.name for c in reply.tool_calls] == ["get_temperature", "set_fan"]
        assert virtual_device.fan.state is PowerState.ON
        assert virtual_device.fan.speed == 80


class TestValidationAndErrors:
    async def test_invalid_arguments_come_back_as_a_correctable_error(self, app, virtual_device, make_agent):
        scripted = ScriptedDeepSeek(
            assistant_tool_calls(("set_light", {"state": "blinking"})),
            assistant_text("Xin lỗi, mình chỉ bật hoặc tắt được đèn."),
        )
        reply = await make_agent(scripted).chat("Làm đèn nhấp nháy.")
        assert "error" in reply.tool_calls[0].result
        assert reply.text  # the turn still completes

    async def test_unknown_tool_is_refused_with_the_valid_list(self, app, virtual_device, make_agent):
        scripted = ScriptedDeepSeek(
            assistant_tool_calls(("open_front_door", {})),
            assistant_text("Mình không điều khiển được cửa."),
        )
        reply = await make_agent(scripted).chat("Mở cửa trước.")
        result = reply.tool_calls[0].result
        assert "unknown tool" in result["error"]
        assert "set_light" in result["available_tools"]

    async def test_unparsable_colour_is_rejected_with_guidance(self, app, virtual_device, make_agent):
        scripted = ScriptedDeepSeek(
            assistant_tool_calls(("set_light", {"state": "on", "color": "vibes"})),
            assistant_text("Bạn muốn màu nào?"),
        )
        reply = await make_agent(scripted).chat("Bật đèn màu vibes.")
        assert "Không nhận ra màu" in reply.tool_calls[0].result["error"]

    async def test_malformed_tool_arguments_json(self, app, virtual_device, make_agent):
        """A model emitting broken JSON must not crash the turn."""
        scripted = ScriptedDeepSeek(
            {
                "choices": [{
                    "message": {
                        "role": "assistant", "content": "",
                        "tool_calls": [{
                            "id": "call_0", "type": "function",
                            "function": {"name": "set_fan", "arguments": "{broken"},
                        }],
                    },
                    "finish_reason": "tool_calls",
                }]
            },
            assistant_text("Xin lỗi, mình gặp lỗi khi xử lý."),
        )
        reply = await make_agent(scripted).chat("bật quạt")
        assert "not valid JSON" in reply.tool_calls[0].result["error"]
        assert reply.text
        assert virtual_device.fan.state is PowerState.OFF, "broken args must not act"

    async def test_device_timeout_is_reported_not_hidden(self, app, make_agent):
        """The model must be told the device did NOT confirm."""
        scripted = ScriptedDeepSeek(
            assistant_tool_calls(("set_fan", {"state": "on"})),
            assistant_text("Thiết bị chưa phản hồi."),
        )
        reply = await make_agent(scripted).chat("Bật quạt.")   # no virtual device running
        result = reply.tool_calls[0].result
        assert result["acknowledged"] is False
        assert result["status"] == "timeout"
        assert "CHƯA được thiết bị xác nhận" in result["advice"]

    @pytest.mark.parametrize("status,match", [
        (401, "rejected the API key"), (402, "insufficient balance"),
        (429, "rate limit"), (500, "HTTP 500"),
    ])
    async def test_provider_errors_are_translated(self, app, make_agent, status, match):
        scripted = ScriptedDeepSeek(status=status, body='{"error":"x"}')
        with pytest.raises(LLMError, match=match):
            await make_agent(scripted).chat("xin chào")


class TestConfirmationFlow:
    async def test_create_automation_requires_confirmation(self, app, virtual_device, make_agent):
        """A persistent rule must not be created by the model alone."""
        rule = {
            "name": "Nóng thì bật quạt",
            "condition": {"metric": "temperature_c", "op": ">", "value": 30},
            "action": {"action": "set_fan", "params": {"state": "on"}},
        }
        scripted = ScriptedDeepSeek(
            assistant_tool_calls(("create_automation", rule)),
            assistant_text("Bạn có muốn mình tạo luật này không?"),
        )
        reply = await make_agent(scripted).chat("Nếu nhiệt độ trên 30 độ thì bật quạt.")

        assert reply.pending_confirmation is not None
        assert reply.pending_confirmation["tool"] == "create_automation"
        preview = reply.pending_confirmation["preview"]
        assert preview["valid"] is True
        assert "nhiệt độ trên 30°C" in preview["human"]

        # Nothing was persisted.
        assert (await app.state.automation.list()) == []

    async def test_confirming_actually_creates_the_rule(self, app, virtual_device, make_agent):
        rule = {
            "name": "Nóng thì bật quạt",
            "condition": {"metric": "temperature_c", "op": ">", "value": 30},
            "action": {"action": "set_fan", "params": {"state": "on"}},
        }
        agent = make_agent(ScriptedDeepSeek())
        result = await agent.confirm_tool("create_automation", rule)
        assert result["status"] == "created"
        rules = await app.state.automation.list()
        assert len(rules) == 1
        assert rules[0]["source"] == "llm"

    async def test_invalid_rule_preview_reports_the_problem(self, app, virtual_device, make_agent):
        scripted = ScriptedDeepSeek(
            assistant_tool_calls(("create_automation", {
                "condition": {"metric": "co2_ppm", "op": ">", "value": 800},
                "action": {"action": "set_fan", "params": {"state": "on"}},
            })),
            assistant_text("Cảm biến đó không có."),
        )
        reply = await make_agent(scripted).chat("Nếu CO2 cao thì bật quạt.")
        assert reply.pending_confirmation["preview"]["valid"] is False
        assert "unknown metric" in reply.pending_confirmation["preview"]["error"]

    async def test_delete_automation_is_also_gated(self, app, virtual_device, make_agent):
        rec = await app.state.automation.create(
            name="x", condition={"metric": "motion", "op": "==", "value": True},
            action={"action": "set_light", "params": {"state": "on"}},
        )
        scripted = ScriptedDeepSeek(
            assistant_tool_calls(("delete_automation", {"id": rec["id"]})),
            assistant_text("Bạn chắc chứ?"),
        )
        reply = await make_agent(scripted).chat(f"Xoá luật {rec['id']}")
        assert reply.pending_confirmation["tool"] == "delete_automation"
        assert len(await app.state.automation.list()) == 1, "must not delete before confirmation"


class TestRoundBudget:
    async def test_budget_is_enforced_and_reported(self, app, virtual_device, make_agent):
        """A model that keeps calling tools must be stopped, not followed."""
        scripted = ScriptedDeepSeek(
            *[assistant_tool_calls(("get_temperature", {})) for _ in range(10)],
        )
        agent = make_agent(scripted, max_tool_rounds=3)
        virtual_device.tick()
        await wait_for(lambda: app.state.registry.latest_readings(), what="telemetry")

        reply = await agent.chat("Nhiệt độ?")
        assert reply.truncated is True
        assert reply.rounds == 3
        # The scripted model returns empty content for the wrap-up call, which
        # real models also occasionally do; the user must still get a message.
        assert reply.text, "a truncated turn must still produce something to show the user"
        assert "kiểm tra" in reply.text or "thực hiện" in reply.text

    async def test_final_summary_request_carries_no_tools(self, app, virtual_device, make_agent):
        scripted = ScriptedDeepSeek(*[assistant_tool_calls(("get_device_status", {})) for _ in range(5)])
        await make_agent(scripted, max_tool_rounds=2).chat("trạng thái?")
        assert "tools" not in scripted.requests[-1], \
            "the wrap-up call must not offer tools, or the model could keep looping"


class TestRequestShape:
    async def test_system_prompt_and_tools_are_sent(self, app, virtual_device, make_agent):
        scripted = ScriptedDeepSeek(assistant_text("Chào bạn!"))
        await make_agent(scripted).chat("Xin chào")
        req = scripted.requests[0]
        assert req["messages"][0]["role"] == "system"
        assert "HomePilot" in req["messages"][0]["content"]
        assert req["tool_choice"] == "auto"
        assert len(req["tools"]) == 12

    async def test_history_is_replayed(self, app, virtual_device, make_agent):
        scripted = ScriptedDeepSeek(assistant_text("Rồi."))
        await make_agent(scripted).chat(
            "và quạt nữa",
            history=[{"role": "user", "content": "tắt đèn"},
                     {"role": "assistant", "content": "Đã tắt đèn."}],
        )
        contents = [m["content"] for m in scripted.requests[0]["messages"]]
        assert "tắt đèn" in contents

    async def test_mock_mode_is_disclosed_in_the_system_prompt(self, app, virtual_device, make_agent):
        scripted = ScriptedDeepSeek(assistant_text("ok"))
        await make_agent(scripted, mock_mode=True).chat("hi")
        assert "MÔ PHỎNG" in scripted.requests[0]["messages"][0]["content"]


class TestColourParsing:
    @pytest.mark.parametrize("text,rgb", [
        ("xanh dương", (0, 0, 255)), ("xanh lá", (0, 255, 0)), ("đỏ", (255, 0, 0)),
        ("vàng", (255, 220, 0)), ("tím", (160, 0, 255)), ("trắng", (255, 255, 255)),
        ("XANH LÁ CÂY", (0, 255, 0)), ("#4f18e9", (79, 24, 233)), ("red", (255, 0, 0)),
    ])
    def test_named_and_hex_colours(self, text, rgb):
        c = parse_color(text)
        assert (c.r, c.g, c.b) == rgb

    def test_bare_xanh_is_flagged_ambiguous_and_defaults_to_blue(self):
        assert is_ambiguous("xanh")
        assert not is_ambiguous("xanh lá")
        assert parse_color("xanh").to_hex() == "#0000ff"

    def test_longest_match_wins(self):
        """'xanh lá' must not be swallowed by the shorter 'xanh'."""
        assert parse_color("màu xanh lá cây").g == 255

    def test_unknown_colour_returns_none(self):
        assert parse_color("ultraviolet sparkle") is None
        assert parse_color("") is None
        assert parse_color(None) is None

    def test_describe_round_trips(self):
        assert describe(parse_color("đỏ")) == "do"


class TestHistoryNotes:
    """Replayed history says which tools each earlier reply really ran."""

    def test_a_reply_without_tools_is_marked_as_changing_nothing(self):
        from homepilot_gateway.api.routes_ai import history_messages

        msgs = history_messages([
            {"role": "user", "content": "tắt đèn đi", "tools": []},
            {"role": "assistant", "content": "Đã tắt đèn.", "tools": []},
        ])
        assert msgs[0] == {"role": "user", "content": "tắt đèn đi"}
        assert msgs[1]["content"].startswith("Đã tắt đèn.")
        assert "không gọi tool nào" in msgs[1]["content"]

    def test_a_reply_with_tools_lists_them_and_their_outcome(self):
        from homepilot_gateway.api.routes_ai import history_messages

        msgs = history_messages([{
            "role": "assistant", "content": "Đã bật đèn.",
            "tools": [{"name": "set_light", "arguments": {"state": "on"},
                       "result": {"status": "applied", "acknowledged": True}}],
        }])
        assert "set_light(state=on) -> applied" in msgs[0]["content"]

    def test_empty_and_other_roles_are_skipped(self):
        from homepilot_gateway.api.routes_ai import history_messages

        assert history_messages([
            {"role": "assistant", "content": "", "tools": []},
            {"role": "tool", "content": "{}", "tools": []},
        ]) == []

    def test_an_echoed_note_is_removed_from_the_reply(self):
        from homepilot_gateway.api.routes_ai import _ECHOED_NOTE

        text = "Đã bật đèn.\n[ghi chú hệ thống: lượt này đã gọi set_light(state=on) -> applied]"
        assert _ECHOED_NOTE.sub("", text).strip() == "Đã bật đèn."

    def test_the_prompt_requires_a_tool_call_for_every_control_request(self):
        from homepilot_ai.llm.prompts import SYSTEM_PROMPT

        assert "Lịch sử không phải trạng" in SYSTEM_PROMPT


class TestDroppedConnection:
    """A keep-alive connection the server already closed costs one retry, not the chat."""

    def _agent(self, app, handler):
        return DeepSeekAgent(
            api_key="test-key", tools=app.state.tool_registry,
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    async def test_one_dropped_connection_is_retried(self, app, virtual_device):
        calls = []

        def handler(request):
            calls.append(request)
            if len(calls) == 1:
                raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
            return httpx.Response(200, json=assistant_text("Chào bạn!"))

        reply = await self._agent(app, handler).chat("Xin chào")
        assert reply.text == "Chào bạn!"
        assert len(calls) == 2

    async def test_a_second_drop_is_reported(self, app, virtual_device):
        def handler(request):
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")

        with pytest.raises(LLMError, match="could not reach DeepSeek"):
            await self._agent(app, handler).chat("Xin chào")
