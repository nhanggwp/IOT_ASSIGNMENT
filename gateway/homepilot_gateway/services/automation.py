"""Natural-language-friendly automation rules, evaluated against live telemetry.

Rules are stored as a small, explicit JSON DSL rather than as code or as a
free-text prompt, for three reasons:

1. The LLM can emit it and the gateway can *validate* it -- a model that
   hallucinates a metric or an operator gets a clear rejection instead of
   silently creating a rule that never fires.
2. It round-trips to a human sentence, so the dashboard can show
   "Nếu nhiệt độ trên 30°C thì bật quạt" for a rule it did not author.
3. It maps cleanly onto a CoreIOT RuleChain later.

Condition grammar::

    condition := {"all": [condition, ...]}
               | {"any": [condition, ...]}
               | {"not": condition}
               | {"metric": <metric>, "op": <op>, "value": <number|bool>}

    metric    := temperature_c | humidity_pct | light_raw | light_lux_est | motion
    op        := > | >= | < | <= | == | !=

Rules are **edge triggered**: the action runs on the false -> true transition,
not on every sample, so a rule does not spam a device at the telemetry rate. A
minimum re-trigger interval guards against a sensor dithering across the
threshold.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from homepilot_contracts import CommandAction, CommandOrigin, SensorReadings, new_id, now_ms

from ..bus import EventBus
from ..db import Database
from .commands import CommandService

log = logging.getLogger(__name__)

METRICS: dict[str, str] = {
    "temperature_c": "nhiệt độ",
    "humidity_pct": "độ ẩm",
    "light_raw": "ánh sáng (raw)",
    "light_lux_est": "ánh sáng",
    "motion": "chuyển động",
}

NUMERIC_METRICS = {"temperature_c", "humidity_pct", "light_raw", "light_lux_est"}
BOOL_METRICS = {"motion"}

OPS: dict[str, Any] = {
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
}

OP_WORDS = {">": "trên", ">=": "từ", "<": "dưới", "<=": "tối đa", "==": "bằng", "!=": "khác"}

UNITS = {"temperature_c": "°C", "humidity_pct": "%", "light_lux_est": " lux", "light_raw": ""}

ALLOWED_ACTIONS = {
    CommandAction.SET_LIGHT.value,
    CommandAction.SET_FAN.value,
    CommandAction.SET_LCD.value,
}

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class AutomationError(ValueError):
    """Raised when a rule definition is invalid."""


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def validate_condition(cond: Any, _depth: int = 0) -> dict[str, Any]:
    """Validate and normalise a condition tree, or raise :class:`AutomationError`."""
    if _depth > 5:
        raise AutomationError("condition nested too deeply (max 5 levels)")
    if not isinstance(cond, dict):
        raise AutomationError(f"condition must be an object, got {type(cond).__name__}")

    for key in ("all", "any"):
        if key in cond:
            branches = cond[key]
            if not isinstance(branches, list) or not branches:
                raise AutomationError(f"'{key}' must be a non-empty list of conditions")
            return {key: [validate_condition(c, _depth + 1) for c in branches]}
    if "not" in cond:
        return {"not": validate_condition(cond["not"], _depth + 1)}

    metric = cond.get("metric")
    op = cond.get("op")
    value = cond.get("value")
    if metric not in METRICS:
        raise AutomationError(
            f"unknown metric {metric!r}; expected one of {', '.join(sorted(METRICS))}"
        )
    if op not in OPS:
        raise AutomationError(f"unknown operator {op!r}; expected one of {', '.join(OPS)}")
    if metric in BOOL_METRICS:
        if not isinstance(value, bool):
            raise AutomationError(f"metric {metric!r} compares against true/false, got {value!r}")
        if op not in ("==", "!="):
            raise AutomationError(f"metric {metric!r} only supports == and !=")
    else:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise AutomationError(f"metric {metric!r} compares against a number, got {value!r}")
        value = float(value)
    return {"metric": metric, "op": op, "value": value}


def validate_action(action: Any) -> dict[str, Any]:
    """Validate a rule action (a single command, or a list of them)."""
    if isinstance(action, list):
        if not action:
            raise AutomationError("action list must not be empty")
        if len(action) > 4:
            raise AutomationError("at most 4 actions per rule")
        return {"steps": [validate_action(a)["steps"][0] for a in action]}
    if not isinstance(action, dict):
        raise AutomationError(f"action must be an object, got {type(action).__name__}")

    if "steps" in action:  # already normalised
        return validate_action(action["steps"])

    name = action.get("action") or action.get("name")
    if name not in ALLOWED_ACTIONS:
        raise AutomationError(
            f"action {name!r} is not permitted in a rule; "
            f"allowed: {', '.join(sorted(ALLOWED_ACTIONS))}"
        )
    params = action.get("params", {})
    if not isinstance(params, dict):
        raise AutomationError("action params must be an object")
    return {"steps": [{"action": name, "params": params}]}


# --------------------------------------------------------------------------- #
# Evaluation
# --------------------------------------------------------------------------- #
def readings_to_metrics(readings: SensorReadings | None) -> dict[str, Any]:
    if readings is None:
        return {}
    return {
        k: v
        for k, v in {
            "temperature_c": readings.temperature_c,
            "humidity_pct": readings.humidity_pct,
            "light_raw": readings.light_raw,
            "light_lux_est": readings.light_lux_est,
            "motion": readings.motion,
        }.items()
        if v is not None
    }


def evaluate_condition(cond: dict[str, Any], metrics: dict[str, Any]) -> bool | None:
    """Evaluate a condition. Returns ``None`` when a needed metric is missing.

    ``None`` (rather than ``False``) matters: a rule whose sensor is offline
    must not be treated as "condition went false", which would re-arm the edge
    trigger and cause a spurious fire when the sensor returns.
    """
    if "all" in cond:
        results = [evaluate_condition(c, metrics) for c in cond["all"]]
        if any(r is False for r in results):
            return False
        return None if any(r is None for r in results) else True
    if "any" in cond:
        results = [evaluate_condition(c, metrics) for c in cond["any"]]
        if any(r is True for r in results):
            return True
        return None if any(r is None for r in results) else False
    if "not" in cond:
        inner = evaluate_condition(cond["not"], metrics)
        return None if inner is None else not inner

    metric = cond["metric"]
    if metric not in metrics:
        return None
    return bool(OPS[cond["op"]](metrics[metric], cond["value"]))


def describe_condition(cond: dict[str, Any]) -> str:
    """Render a condition as a Vietnamese phrase for the dashboard and the LLM."""
    if "all" in cond:
        return " và ".join(describe_condition(c) for c in cond["all"])
    if "any" in cond:
        return " hoặc ".join(describe_condition(c) for c in cond["any"])
    if "not" in cond:
        return f"không ({describe_condition(cond['not'])})"
    metric, op, value = cond["metric"], cond["op"], cond["value"]
    if metric == "motion":
        return "có người" if (value is True) == (op == "==") else "không có người"
    unit = UNITS.get(metric, "")
    num = f"{value:g}"
    return f"{METRICS[metric]} {OP_WORDS[op]} {num}{unit}"


def describe_action(action: dict[str, Any]) -> str:
    parts = []
    for step in action.get("steps", []):
        name, params = step["action"], step.get("params", {})
        state = params.get("state")
        if name == "set_light":
            parts.append("bật đèn" if state == "on" else "tắt đèn")
        elif name == "set_fan":
            parts.append("bật quạt" if state == "on" else "tắt quạt")
        elif name == "set_lcd":
            parts.append("hiển thị LCD")
        else:
            parts.append(name)
    return " và ".join(parts) or "không làm gì"


def describe_rule(condition: dict[str, Any], action: dict[str, Any]) -> str:
    return f"Nếu {describe_condition(condition)} thì {describe_action(action)}"


# --------------------------------------------------------------------------- #
# Engine
# --------------------------------------------------------------------------- #
@dataclass
class RuleRuntime:
    """Per-rule state that lives in memory, not in SQLite."""

    last_value: bool | None = None
    last_fired_at: int | None = None
    error: str | None = None


@dataclass
class AutomationEngine:
    """Evaluates all enabled rules whenever fresh telemetry lands."""

    db: Database
    commands: CommandService
    bus: EventBus
    min_retrigger_s: int = 60
    enabled: bool = True
    _runtime: dict[str, RuleRuntime] = field(default_factory=dict)

    # ------------------------------------------------------------- CRUD --
    async def create(
        self,
        *,
        name: str,
        condition: Any,
        action: Any,
        description: str = "",
        source: str = "user",
        enabled: bool = True,
        rule_id: str | None = None,
    ) -> dict[str, Any]:
        cond = validate_condition(condition)
        act = validate_action(action)
        if rule_id is not None and not _ID_RE.match(rule_id):
            raise AutomationError("rule id must be 1-64 chars of A-Z a-z 0-9 _ -")
        ts = now_ms()
        rec = {
            "id": rule_id or new_id()[:12],
            "name": name.strip() or describe_rule(cond, act),
            "description": description or describe_rule(cond, act),
            "enabled": enabled,
            "condition": cond,
            "action": act,
            "created_at": ts,
            "updated_at": ts,
            "last_fired_at": None,
            "fire_count": 0,
            "source": source,
        }
        await self.db.upsert_automation(rec)
        self._runtime[rec["id"]] = RuleRuntime()
        log.info("automation created: %s (%s)", rec["id"], rec["description"])
        await self.db.add_event(
            ts, "automation_created", rec["description"], data={"id": rec["id"], "source": source}
        )
        self.bus.emit("automation_created", automation=rec)
        return rec

    async def list(self) -> list[dict[str, Any]]:
        rules = await self.db.list_automations()
        for r in rules:
            rt = self._runtime.get(r["id"])
            r["currently_true"] = rt.last_value if rt else None
            r["human"] = describe_rule(r["condition"], r["action"])
        return rules

    async def get(self, rule_id: str) -> dict[str, Any] | None:
        rec = await self.db.get_automation(rule_id)
        if rec:
            rec["human"] = describe_rule(rec["condition"], rec["action"])
        return rec

    async def delete(self, rule_id: str) -> bool:
        ok = await self.db.delete_automation(rule_id)
        self._runtime.pop(rule_id, None)
        if ok:
            await self.db.add_event(now_ms(), "automation_deleted", f"rule {rule_id} removed")
            self.bus.emit("automation_deleted", id=rule_id)
        return ok

    async def set_enabled(self, rule_id: str, enabled: bool) -> bool:
        ok = await self.db.set_automation_enabled(rule_id, enabled, now_ms())
        if ok:
            self._runtime.setdefault(rule_id, RuleRuntime()).last_value = None
            self.bus.emit("automation_updated", id=rule_id, enabled=enabled)
        return ok

    # -------------------------------------------------------- evaluation --
    async def evaluate(self, readings: SensorReadings | None) -> list[dict[str, Any]]:
        """Evaluate every enabled rule against ``readings``; fire the ones that just became true."""
        if not self.enabled:
            return []
        metrics = readings_to_metrics(readings)
        if not metrics:
            return []

        fired: list[dict[str, Any]] = []
        now = now_ms()
        for rule in await self.db.list_automations():
            if not rule["enabled"]:
                continue
            rt = self._runtime.setdefault(rule["id"], RuleRuntime())
            try:
                value = evaluate_condition(rule["condition"], metrics)
            except Exception as exc:  # malformed rule that slipped through
                rt.error = str(exc)
                log.warning("automation %s failed to evaluate: %s", rule["id"], exc)
                continue

            if value is None:
                continue  # missing metric: hold previous edge state

            previous, rt.last_value = rt.last_value, value
            if not (value and previous is not True):
                continue  # not a rising edge

            if rt.last_fired_at and (now - rt.last_fired_at) < self.min_retrigger_s * 1000:
                log.debug("automation %s suppressed (re-trigger window)", rule["id"])
                continue

            rt.last_fired_at = now
            results = await self._fire(rule)
            fired.append({"rule": rule, "results": results})
        return fired

    async def _fire(self, rule: dict[str, Any]) -> list[dict[str, Any]]:
        human = describe_rule(rule["condition"], rule["action"])
        log.info("automation fired: %s -- %s", rule["id"], human)
        results = []
        for step in rule["action"]["steps"]:
            res = await self.commands.send(
                step["action"], step.get("params", {}), issued_by=CommandOrigin.AUTOMATION
            )
            results.append(res.to_dict())
        await self.db.mark_automation_fired(rule["id"], now_ms())
        await self.db.add_event(
            now_ms(), "automation_fired", human,
            severity="info", data={"id": rule["id"], "results": results},
        )
        self.bus.emit("automation_fired", id=rule["id"], name=rule["name"], human=human, results=results)
        return results
