"""The tools the LLM may call, and the validation around them.

Design rules, in priority order:

1. **The model never touches hardware or the shell.** A tool call is a JSON
   document naming a registered tool; the handler is ordinary Python in this
   repository that goes through :class:`CommandService`. There is no `exec`,
   no shell, no file access and no dynamic dispatch on model-supplied names.

2. **Every argument is re-validated here**, with Pydantic, before anything is
   published. A hallucinated colour, an out-of-range brightness or an unknown
   metric is rejected with a message the model can act on, not forwarded.

3. **Persistent or risky actions need human confirmation.** Creating or
   deleting an automation rule outlives the conversation, so those tools do
   not act: they return a ``confirmation_required`` envelope describing what
   *would* happen. The UI shows it, and only an explicit user confirmation
   calls the committing path.

4. **Tool results are facts, not instructions.** Results are returned as data
   for the model to narrate; nothing in a result is interpreted as a command.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from homepilot_contracts import CommandAction, CommandOrigin, PowerState
from pydantic import BaseModel, Field, ValidationError

from . import morse
from .colors import describe, is_ambiguous, parse_color

log = logging.getLogger("homepilot.llm.tools")

#: Tools whose effect outlives the conversation and therefore need a human yes.
CONFIRMATION_REQUIRED = {"create_automation", "delete_automation"}


class ToolError(Exception):
    """Raised when a tool call cannot be honoured; the text goes back to the model."""


# --------------------------------------------------------------------------- #
# Argument schemas -- the contract between the model and the backend
# --------------------------------------------------------------------------- #
class NoArgs(BaseModel):
    model_config = {"extra": "ignore"}


class SetLightArgs(BaseModel):
    model_config = {"extra": "ignore"}
    state: Literal["on", "off"]
    color: str | dict | None = Field(
        default=None, description="Vietnamese/English colour name or #rrggbb"
    )
    brightness: int | None = Field(default=None, ge=0, le=100)


class SetFanArgs(BaseModel):
    model_config = {"extra": "ignore"}
    state: Literal["on", "off"]
    speed: int | None = Field(default=None, ge=0, le=100)


class SetLcdArgs(BaseModel):
    model_config = {"extra": "ignore"}
    line1: str = Field(default="", max_length=64)
    line2: str = Field(default="", max_length=64)


class BlinkMorseArgs(BaseModel):
    model_config = {"extra": "ignore"}
    text: str = Field(min_length=1, max_length=40)
    color: str | None = None
    unit_ms: int = Field(default=300, ge=150, le=1000)


class CreateAutomationArgs(BaseModel):
    model_config = {"extra": "ignore"}
    name: str = Field(default="", max_length=120)
    condition: dict = Field(description="HomePilot condition DSL object")
    action: dict | list = Field(description="one action object, or a list of them")


class DeleteAutomationArgs(BaseModel):
    model_config = {"extra": "ignore"}
    id: str = Field(min_length=1, max_length=64)


@dataclass
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Callable[[Any], Awaitable[dict[str, Any]]]
    parameters: dict[str, Any]
    confirm: bool = False

    def spec(self) -> dict[str, Any]:
        """OpenAI/DeepSeek-compatible function-calling spec."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


def _obj(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or []}


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #
class ToolRegistry:
    """Binds the tool specs to live gateway services."""

    def __init__(self, *, registry: Any, commands: Any, automation: Any, db: Any) -> None:
        self._registry = registry
        self._commands = commands
        self._automation = automation
        self._db = db
        self._tools: dict[str, Tool] = {}
        self._morse_task: asyncio.Task[None] | None = None
        self._build()

    # ------------------------------------------------------------- public --
    @property
    def tools(self) -> dict[str, Tool]:
        return self._tools

    def specs(self) -> list[dict[str, Any]]:
        return [t.spec() for t in self._tools.values()]

    def names(self) -> list[str]:
        return list(self._tools)

    async def call(
        self, name: str, arguments: dict[str, Any], *, confirmed: bool = False
    ) -> dict[str, Any]:
        """Validate and run one tool call. Never raises for model-caused errors.

        Errors come back as ``{"error": ...}`` so the model can correct itself
        in the next round rather than the whole turn failing.
        """
        tool = self._tools.get(name)
        if tool is None:
            return {
                "error": f"unknown tool {name!r}",
                "available_tools": self.names(),
            }
        try:
            args = tool.args_model.model_validate(arguments or {})
        except ValidationError as exc:
            return {"error": "invalid arguments", "details": _terse(exc)}

        if tool.confirm and not confirmed:
            return {
                "status": "confirmation_required",
                "tool": name,
                "arguments": arguments,
                "message": (
                    "Thao tác này thay đổi cấu hình lâu dài nên cần người dùng xác nhận. "
                    "Hãy mô tả thay đổi và hỏi người dùng có đồng ý không."
                ),
                "preview": await self._preview(name, args),
            }

        try:
            return await tool.handler(args)
        except ToolError as exc:
            return {"error": str(exc)}
        except Exception as exc:
            log.exception("tool %s failed", name)
            return {"error": f"internal error running {name}: {exc}"}

    # ------------------------------------------------------------ handlers --
    def _build(self) -> None:
        add = self._add

        add(
            "get_temperature", "Đọc nhiệt độ hiện tại trong phòng (°C).",
            NoArgs, self._get_temperature, _obj({}),
        )
        add(
            "get_humidity", "Đọc độ ẩm tương đối hiện tại (%).",
            NoArgs, self._get_humidity, _obj({}),
        )
        add(
            "get_light_level",
            "Đọc mức ánh sáng môi trường (giá trị ADC thô và ước lượng lux).",
            NoArgs, self._get_light, _obj({}),
        )
        add(
            "get_motion_status", "Kiểm tra cảm biến PIR có phát hiện chuyển động không.",
            NoArgs, self._get_motion, _obj({}),
        )
        add(
            "get_device_status",
            "Trạng thái thiết bị: đèn RGB, quạt, kết nối, firmware, thời gian hoạt động.",
            NoArgs, self._get_device_status, _obj({}),
        )
        add(
            "set_light",
            "Bật/tắt đèn RGB và đặt màu, độ sáng. Màu nhận tên tiếng Việt "
            "('xanh dương', 'xanh lá', 'đỏ') hoặc mã hex '#rrggbb'.",
            SetLightArgs, self._set_light,
            _obj(
                {
                    "state": {"type": "string", "enum": ["on", "off"]},
                    "color": {
                        "type": "string",
                        "description": "Tên màu tiếng Việt hoặc #rrggbb. Bỏ qua để giữ màu cũ.",
                    },
                    "brightness": {"type": "integer", "minimum": 0, "maximum": 100},
                },
                ["state"],
            ),
        )
        add(
            "set_fan", "Bật/tắt quạt mini và đặt tốc độ (0-100).",
            SetFanArgs, self._set_fan,
            _obj(
                {
                    "state": {"type": "string", "enum": ["on", "off"]},
                    "speed": {"type": "integer", "minimum": 0, "maximum": 100},
                },
                ["state"],
            ),
        )
        add(
            "set_lcd",
            "Hiện chữ lên màn hình LCD 16x2 của bộ điều khiển (2 dòng, mỗi dòng tối đa "
            "16 ký tự). Dấu tiếng Việt sẽ bị bỏ vì LCD không hiển thị được. Chữ hiện "
            "khoảng 30 giây rồi màn hình quay lại số đo cảm biến.",
            SetLcdArgs, self._set_lcd,
            _obj(
                {
                    "line1": {"type": "string", "description": "Dòng trên, tối đa 16 ký tự"},
                    "line2": {"type": "string", "description": "Dòng dưới, tối đa 16 ký tự"},
                },
                ["line1"],
            ),
        )
        add(
            "blink_morse",
            "Nháy đèn RGB theo mã Morse quốc tế cho một đoạn chữ ngắn (tối đa 40 ký tự; "
            "dấu tiếng Việt bị bỏ). Chạy nền, tool trả về ngay kèm thời lượng ước tính; "
            "xong thì đèn trở lại trạng thái trước đó.",
            BlinkMorseArgs, self._blink_morse,
            _obj(
                {
                    "text": {"type": "string", "description": "Đoạn chữ cần nháy"},
                    "color": {"type": "string", "description": "Màu đèn khi sáng, mặc định trắng"},
                    "unit_ms": {
                        "type": "integer", "minimum": 150, "maximum": 1000,
                        "description": "Độ dài một chấm (ms), mặc định 300",
                    },
                },
                ["text"],
            ),
        )
        add(
            "create_automation",
            "Tạo luật tự động hoá. Điều kiện dùng DSL: "
            '{"metric":"temperature_c","op":">","value":30} hoặc '
            '{"all":[...]} / {"any":[...]}. '
            "metric ∈ temperature_c, humidity_pct, light_raw, light_lux_est, motion. "
            'Hành động: {"action":"set_fan","params":{"state":"on"}}.',
            CreateAutomationArgs, self._create_automation,
            _obj(
                {
                    "name": {"type": "string", "description": "Tên ngắn cho luật"},
                    "condition": {"type": "object", "description": "Điều kiện theo DSL HomePilot"},
                    "action": {
                        "type": "object",
                        "description": 'Hành động, ví dụ {"action":"set_fan","params":{"state":"on"}}',
                    },
                },
                ["condition", "action"],
            ),
            confirm=True,
        )
        add(
            "list_automations", "Liệt kê các luật tự động hoá đang có.",
            NoArgs, self._list_automations, _obj({}),
        )
        add(
            "delete_automation", "Xoá một luật tự động hoá theo id.",
            DeleteAutomationArgs, self._delete_automation,
            _obj({"id": {"type": "string"}}, ["id"]),
            confirm=True,
        )

    def _add(
        self, name: str, description: str, args_model: type[BaseModel],
        handler: Callable[[Any], Awaitable[dict[str, Any]]], parameters: dict[str, Any],
        *, confirm: bool = False,
    ) -> None:
        self._tools[name] = Tool(
            name=name, description=description, args_model=args_model,
            handler=handler, parameters=parameters, confirm=confirm,
        )

    # ------------------------------------------------------------ sensors --
    def _readings(self) -> Any:
        r = self._registry.latest_readings()
        if r is None:
            raise ToolError(
                "Chưa có dữ liệu cảm biến. Thiết bị có thể chưa kết nối MQTT "
                "hoặc chưa gửi telemetry lần nào."
            )
        return r

    async def _get_temperature(self, _: NoArgs) -> dict[str, Any]:
        r = self._readings()
        if r.temperature_c is None:
            raise ToolError("Cảm biến nhiệt độ hiện không có dữ liệu hợp lệ (DHT20 lỗi đọc?).")
        return {"temperature_c": r.temperature_c, "unit": "°C"}

    async def _get_humidity(self, _: NoArgs) -> dict[str, Any]:
        r = self._readings()
        if r.humidity_pct is None:
            raise ToolError("Cảm biến độ ẩm hiện không có dữ liệu hợp lệ.")
        return {"humidity_pct": r.humidity_pct, "unit": "%"}

    async def _get_light(self, _: NoArgs) -> dict[str, Any]:
        r = self._readings()
        if r.light_raw is None and r.light_lux_est is None:
            raise ToolError("Cảm biến ánh sáng hiện không có dữ liệu.")
        raw = r.light_raw
        return {
            "light_raw": raw,
            "light_lux_est": r.light_lux_est,
            "scale": "ADC 12-bit, 0-4095",
            "qualitative": _light_word(raw),
        }

    async def _get_motion(self, _: NoArgs) -> dict[str, Any]:
        r = self._readings()
        if r.motion is None:
            raise ToolError("Cảm biến chuyển động hiện không có dữ liệu.")
        return {"motion": r.motion, "description": "có người" if r.motion else "không có người"}

    async def _get_device_status(self, _: NoArgs) -> dict[str, Any]:
        devices = self._registry.as_list()
        if not devices:
            raise ToolError("Chưa có thiết bị nào kết nối tới gateway.")
        return {"devices": devices, "count": len(devices)}

    # ---------------------------------------------------------- actuators --
    async def _set_light(self, args: SetLightArgs) -> dict[str, Any]:
        params: dict[str, Any] = {"state": args.state}
        note = None
        if args.color is not None:
            rgb = parse_color(args.color)
            if rgb is None:
                raise ToolError(
                    f"Không nhận ra màu {args.color!r}. Dùng tên tiếng Việt "
                    f"('xanh dương', 'xanh lá', 'đỏ', 'vàng', 'tím', 'trắng') hoặc mã hex #rrggbb."
                )
            params["color"] = rgb.model_dump()
            if is_ambiguous(str(args.color)):
                note = (
                    "'xanh' có thể là xanh dương hoặc xanh lá; đã chọn xanh dương. "
                    "Hãy xác nhận lại với người dùng nếu cần."
                )
        if args.brightness is not None:
            params["brightness"] = args.brightness

        result = await self._commands.send(
            CommandAction.SET_LIGHT, params, issued_by=CommandOrigin.LLM
        )
        out = _command_out(result)
        if note:
            out["note"] = note
        if result.ok and "color" in params:
            out["color_name"] = describe(parse_color(args.color))  # type: ignore[arg-type]
        return out

    async def _set_fan(self, args: SetFanArgs) -> dict[str, Any]:
        params: dict[str, Any] = {"state": args.state}
        if args.speed is not None:
            params["speed"] = args.speed
        result = await self._commands.send(
            CommandAction.SET_FAN, params, issued_by=CommandOrigin.LLM
        )
        return _command_out(result)

    async def _set_lcd(self, args: SetLcdArgs) -> dict[str, Any]:
        l1, l2 = morse.to_ascii(args.line1), morse.to_ascii(args.line2)
        truncated = len(l1) > 16 or len(l2) > 16
        params = {"line1": l1[:16], "line2": l2[:16]}
        result = await self._commands.send(
            CommandAction.SET_LCD, params, issued_by=CommandOrigin.LLM
        )
        out = _command_out(result)
        out["shown"] = params
        if truncated:
            out["note"] = "Một dòng dài hơn 16 ký tự nên đã bị cắt."
        return out

    async def _blink_morse(self, args: BlinkMorseArgs) -> dict[str, Any]:
        if self._morse_task is not None and not self._morse_task.done():
            raise ToolError("Đèn đang nháy một đoạn Morse khác; đợi xong rồi thử lại.")
        codes = morse.encode(args.text)
        if not any(c != "/" for c in codes):
            raise ToolError("Đoạn chữ không có ký tự nào nháy được bằng Morse.")
        rgb = parse_color(args.color or "trắng")
        if rgb is None:
            raise ToolError(f"Không nhận ra màu {args.color!r}.")
        steps = morse.timeline(codes, args.unit_ms / 1000)
        seconds = round(sum(d for _, d in steps), 1)

        self._morse_task = asyncio.create_task(self._run_morse(steps, rgb.model_dump()))
        out: dict[str, Any] = {
            "status": "started",
            "text_sent": morse.to_ascii(args.text),
            "morse": " ".join(codes),
            "estimated_seconds": seconds,
        }
        if skipped := morse.unsupported(args.text):
            out["skipped_characters"] = skipped
        return out

    async def _run_morse(self, steps: list[tuple[bool, float]], color: dict[str, int]) -> None:
        """Drive the light through the timeline, then put it back as it was.

        Edges are scheduled against the clock, not chained sleeps: each command
        waits for the device's ack, and subtracting that latency keeps the
        rhythm readable instead of every dot stretching by a round trip.
        """
        prev = self._light_state()
        loop = asyncio.get_running_loop()
        t = loop.time()
        try:
            for on, dur in steps:
                params: dict[str, Any] = {"state": "on" if on else "off"}
                if on:
                    params.update(color=color, brightness=100)
                await self._commands.send(
                    CommandAction.SET_LIGHT, params, issued_by=CommandOrigin.LLM
                )
                t += dur
                await asyncio.sleep(max(0.0, t - loop.time()))
        except Exception:
            log.exception("morse: blinking stopped early")
        finally:
            restore: dict[str, Any] = {"state": "off"}
            if prev is not None and prev.get("state") == "on":
                restore = {
                    "state": "on",
                    "color": prev.get("color"),
                    "brightness": prev.get("brightness", 100),
                }
            try:
                await self._commands.send(
                    CommandAction.SET_LIGHT, restore, issued_by=CommandOrigin.LLM
                )
            except Exception:
                log.exception("morse: could not restore the light")

    def _light_state(self) -> dict[str, Any] | None:
        """The light as the controller last reported it (the sensor node has none)."""
        target = self._commands.resolve_device(None)
        for dev in self._registry.as_list():
            if dev.get("device_id") == target and dev.get("light"):
                light = dev["light"]
                return {k: light.get(k) for k in ("state", "color", "brightness")}
        return None

    # --------------------------------------------------------- automation --
    async def _create_automation(self, args: CreateAutomationArgs) -> dict[str, Any]:
        from homepilot_gateway.services.automation import AutomationError, describe_rule

        try:
            rec = await self._automation.create(
                name=args.name, condition=args.condition, action=args.action, source="llm"
            )
        except AutomationError as exc:
            raise ToolError(f"Luật không hợp lệ: {exc}") from exc
        return {
            "status": "created",
            "id": rec["id"],
            "human": describe_rule(rec["condition"], rec["action"]),
        }

    async def _list_automations(self, _: NoArgs) -> dict[str, Any]:
        rules = await self._automation.list()
        return {
            "count": len(rules),
            "automations": [
                {
                    "id": r["id"], "name": r["name"], "enabled": r["enabled"],
                    "human": r.get("human", ""), "fire_count": r["fire_count"],
                }
                for r in rules
            ],
        }

    async def _delete_automation(self, args: DeleteAutomationArgs) -> dict[str, Any]:
        ok = await self._automation.delete(args.id)
        if not ok:
            raise ToolError(f"Không tìm thấy luật id={args.id!r}.")
        return {"status": "deleted", "id": args.id}

    # ------------------------------------------------------------ preview --
    async def _preview(self, name: str, args: BaseModel) -> dict[str, Any]:
        """Describe what a confirmation-gated tool *would* do, without doing it."""
        from homepilot_gateway.services.automation import (
            AutomationError,
            describe_rule,
            validate_action,
            validate_condition,
        )

        if name == "create_automation":
            try:
                cond = validate_condition(args.condition)  # type: ignore[attr-defined]
                act = validate_action(args.action)  # type: ignore[attr-defined]
            except AutomationError as exc:
                return {"valid": False, "error": str(exc)}
            return {"valid": True, "human": describe_rule(cond, act)}
        if name == "delete_automation":
            rec = await self._automation.get(args.id)  # type: ignore[attr-defined]
            if rec is None:
                return {"valid": False, "error": f"không có luật id={args.id}"}  # type: ignore[attr-defined]
            return {"valid": True, "human": f"Xoá luật: {rec.get('human', rec['name'])}"}
        return {}


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _command_out(result: Any) -> dict[str, Any]:
    """Shape a CommandResult for the model.

    Deliberately reports the *acknowledged* outcome, so the model says "đã bật
    đèn" only when a device confirmed it, and reports the failure otherwise.
    """
    out = {
        "status": result.status,
        "acknowledged": result.acknowledged,
        "device_id": result.device_id,
        "command_id": result.command_id,
    }
    if result.latency_ms is not None:
        out["latency_ms"] = result.latency_ms
    if not result.ok:
        out["error"] = result.error or f"thiết bị không xác nhận ({result.status})"
        out["advice"] = "Hãy báo cho người dùng rằng lệnh CHƯA được thiết bị xác nhận."
    return out


def _light_word(raw: int | None) -> str:
    if raw is None:
        return "không rõ"
    if raw < 300:
        return "rất tối"
    if raw < 900:
        return "tối"
    if raw < 2000:
        return "vừa"
    return "sáng"


def _terse(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(p) for p in e.get('loc', ())) or 'arg'}: {e.get('msg', 'invalid')}"
        for e in exc.errors()[:3]
    )
