"""CRUD for automation rules, plus a dry-run validator.

``/validate`` exists so the dashboard (and the LLM confirmation flow) can show
a rule in human form, and catch a malformed condition, before anything is
persisted.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from ..schemas import AutomationCreateRequest, AutomationToggleRequest
from ..services.automation import (
    METRICS,
    OPS,
    AutomationError,
    describe_rule,
    validate_action,
    validate_condition,
)
from .deps import get_automation

router = APIRouter(prefix="/api/automations", tags=["automations"])


class ValidateRequest(BaseModel):
    condition: dict[str, Any]
    action: dict[str, Any] | list[dict[str, Any]]


@router.get("", summary="List automation rules")
async def list_rules(automation: Any = Depends(get_automation)) -> dict[str, Any]:
    rules = await automation.list()
    return {"automations": rules, "count": len(rules)}


@router.get("/schema", summary="The condition/action DSL this gateway accepts")
async def schema() -> dict[str, Any]:
    return {
        "metrics": {k: {"label": v, "type": "bool" if k == "motion" else "number"}
                    for k, v in METRICS.items()},
        "operators": list(OPS),
        "actions": ["set_light", "set_fan", "set_lcd"],
        "condition_forms": [
            {"metric": "temperature_c", "op": ">", "value": 30},
            {"all": [{"metric": "motion", "op": "==", "value": True},
                     {"metric": "light_raw", "op": "<", "value": 800}]},
            {"any": ["<condition>", "..."]},
            {"not": "<condition>"},
        ],
        "example": {
            "name": "Nóng thì bật quạt",
            "condition": {"metric": "temperature_c", "op": ">", "value": 30},
            "action": {"action": "set_fan", "params": {"state": "on"}},
        },
    }


@router.post("/validate", summary="Check a rule without saving it")
async def validate(req: ValidateRequest) -> dict[str, Any]:
    try:
        cond = validate_condition(req.condition)
        act = validate_action(req.action)
    except AutomationError as exc:
        return {"valid": False, "error": str(exc)}
    return {"valid": True, "human": describe_rule(cond, act), "condition": cond, "action": act}


@router.post("", status_code=status.HTTP_201_CREATED, summary="Create a rule")
async def create(
    req: AutomationCreateRequest, automation: Any = Depends(get_automation)
) -> dict[str, Any]:
    try:
        return await automation.create(
            name=req.name, condition=req.condition, action=req.action,
            description=req.description, enabled=req.enabled, source="user",
        )
    except AutomationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


@router.get("/{rule_id}", summary="One rule")
async def get_rule(rule_id: str, automation: Any = Depends(get_automation)) -> dict[str, Any]:
    rec = await automation.get(rule_id)
    if rec is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no automation {rule_id!r}")
    return rec


@router.patch("/{rule_id}", summary="Enable or disable a rule")
async def toggle(
    rule_id: str, req: AutomationToggleRequest, automation: Any = Depends(get_automation)
) -> dict[str, Any]:
    if not await automation.set_enabled(rule_id, req.enabled):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no automation {rule_id!r}")
    return {"id": rule_id, "enabled": req.enabled}


@router.delete("/{rule_id}", summary="Delete a rule")
async def delete(rule_id: str, automation: Any = Depends(get_automation)) -> dict[str, Any]:
    if not await automation.delete(rule_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no automation {rule_id!r}")
    return {"id": rule_id, "deleted": True}
