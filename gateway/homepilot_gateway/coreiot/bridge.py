"""Maps CoreIOT RPC method names onto HomePilot commands.

The mapping is explicit and closed: an unknown method is refused rather than
forwarded. CoreIOT is a remote system, so a method name arriving from it is
untrusted input -- it selects from this table, it never names an action
directly.

Method names follow the ThingsBoard widget convention (``setValue`` from a
switch widget, ``getValue`` from a toggle's initial read), plus explicit
HomePilot methods for RuleChain actions.
"""

from __future__ import annotations

import logging
from typing import Any

from homepilot_contracts import CommandAction, CommandOrigin

log = logging.getLogger("homepilot.coreiot.bridge")


class CoreIotBridge:
    """Executes CoreIOT RPC calls against the gateway's services."""

    def __init__(self, *, commands: Any, registry: Any, automation: Any = None) -> None:
        self._commands = commands
        self._registry = registry
        self._automation = automation

    async def handle_rpc(self, method: str, params: dict[str, Any] | Any) -> dict[str, Any]:
        """Dispatch one RPC. Always returns a dict; never raises to the caller."""
        method = (method or "").strip()
        log.info("coreiot rpc: %s(%s)", method, params)

        try:
            match method:
                case "setLightState" | "setLedState":
                    return await self._set_light(self._as_bool(params))
                case "setFanState":
                    return await self._set_fan(self._as_bool(params))
                case "setLightColor":
                    return await self._set_light_color(params)
                case "setValue":
                    # A ThingsBoard switch widget sends a bare boolean; without
                    # a target in params we cannot tell which actuator it means.
                    target = (params or {}).get("target") if isinstance(params, dict) else None
                    if target == "fan":
                        return await self._set_fan(self._as_bool(params))
                    if target in ("light", "led"):
                        return await self._set_light(self._as_bool(params))
                    return {
                        "success": False,
                        "error": (
                            "ambiguous setValue: add \"target\":\"fan\" or \"target\":\"light\" "
                            "to the widget's RPC params"
                        ),
                    }
                case "getValue" | "getDeviceState":
                    return self._state()
                case "getTelemetry":
                    r = self._registry.latest_readings()
                    return {
                        "success": True,
                        "readings": r.model_dump(mode="json", exclude_none=True) if r else None,
                    }
                case "listAutomations":
                    if self._automation is None:
                        return {"success": False, "error": "automation engine disabled"}
                    return {"success": True, "automations": await self._automation.list()}
                case _:
                    return {
                        "success": False,
                        "error": f"unsupported RPC method {method!r}",
                        "supported": [
                            "setLightState", "setFanState", "setLightColor",
                            "setValue", "getValue", "getTelemetry", "listAutomations",
                        ],
                    }
        except Exception as exc:
            log.exception("coreiot rpc %s failed", method)
            return {"success": False, "error": str(exc)}

    # ------------------------------------------------------------ actions --
    async def _set_light(self, on: bool) -> dict[str, Any]:
        result = await self._commands.send(
            CommandAction.SET_LIGHT, {"state": "on" if on else "off"},
            issued_by=CommandOrigin.COREIOT,
        )
        return self._result(result)

    async def _set_fan(self, on: bool) -> dict[str, Any]:
        result = await self._commands.send(
            CommandAction.SET_FAN, {"state": "on" if on else "off"},
            issued_by=CommandOrigin.COREIOT,
        )
        return self._result(result)

    async def _set_light_color(self, params: Any) -> dict[str, Any]:
        from homepilot_ai.llm.colors import parse_color

        raw = params.get("color") if isinstance(params, dict) else params
        rgb = parse_color(raw)
        if rgb is None:
            return {"success": False, "error": f"unrecognised colour {raw!r}"}
        result = await self._commands.send(
            CommandAction.SET_LIGHT, {"state": "on", "color": rgb.model_dump()},
            issued_by=CommandOrigin.COREIOT,
        )
        return self._result(result)

    # ------------------------------------------------------------ helpers --
    def _state(self) -> dict[str, Any]:
        rec = self._registry.primary_controller()
        if rec is None:
            return {"success": False, "error": "no device known to the gateway"}
        d = rec.to_dict()
        return {
            "success": True,
            "light": d["light"], "fan": d["fan"],
            "online": d["online"], "device_id": d["device_id"],
        }

    @staticmethod
    def _result(result: Any) -> dict[str, Any]:
        return {
            "success": result.ok,
            "acknowledged": result.acknowledged,
            "status": result.status,
            "command_id": result.command_id,
            "error": result.error,
        }

    @staticmethod
    def _as_bool(params: Any) -> bool:
        """Coerce the several shapes a ThingsBoard widget may send."""
        if isinstance(params, bool):
            return params
        if isinstance(params, (int, float)):
            return bool(params)
        if isinstance(params, str):
            return params.strip().lower() in ("true", "on", "1", "yes")
        if isinstance(params, dict):
            for key in ("value", "state", "enabled", "on"):
                if key in params:
                    return CoreIotBridge._as_bool(params[key])
        return False
