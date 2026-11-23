"""Device listing and actuator control.

Every endpoint that changes something returns the *acknowledged* outcome, and
answers HTTP 202 rather than 200 when the device did not confirm. A dashboard
can therefore distinguish "the light is on" from "we asked and nobody
answered" without inspecting the body.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from homepilot_contracts import CommandAction, CommandOrigin

from ..schemas import (
    CommandResponse,
    FanCommandRequest,
    LcdCommandRequest,
    LightCommandRequest,
    RawCommandRequest,
)
from ..services.commands import CommandError
from .deps import get_commands, get_db, get_registry

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/devices", tags=["devices"])


def _respond(result: Any, response: Response) -> CommandResponse:
    """200 when the device acknowledged, 202 when it did not."""
    if not result.ok:
        response.status_code = status.HTTP_202_ACCEPTED
    return CommandResponse(**result.to_dict())


@router.get("", summary="List every device the gateway has heard from")
async def list_devices(registry: Any = Depends(get_registry)) -> dict[str, Any]:
    devices = registry.as_list()
    return {
        "devices": devices,
        "count": len(devices),
        "online": sum(1 for d in devices if d["online"]),
    }


@router.get("/{device_id}", summary="One device's current state")
async def get_device(device_id: str, registry: Any = Depends(get_registry)) -> dict[str, Any]:
    rec = registry.get(device_id)
    if rec is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown device {device_id!r}")
    return rec.to_dict()


@router.post("/light", response_model=CommandResponse, summary="Control the RGB LED")
async def set_light(
    req: LightCommandRequest, response: Response, commands: Any = Depends(get_commands)
) -> CommandResponse:
    from homepilot_ai.llm.colors import parse_color

    params: dict[str, Any] = {"state": req.state}
    if req.color is not None:
        rgb = parse_color(req.color)
        if rgb is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"unrecognised colour {req.color!r}; use #rrggbb, {{r,g,b}} or a known name",
            )
        params["color"] = rgb.model_dump()
    if req.brightness is not None:
        params["brightness"] = req.brightness

    try:
        result = await commands.send(
            CommandAction.SET_LIGHT, params,
            device_id=req.device_id, issued_by=CommandOrigin.USER,
        )
    except CommandError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return _respond(result, response)


@router.post("/fan", response_model=CommandResponse, summary="Control the mini fan")
async def set_fan(
    req: FanCommandRequest, response: Response, commands: Any = Depends(get_commands)
) -> CommandResponse:
    params: dict[str, Any] = {"state": req.state}
    if req.speed is not None:
        params["speed"] = req.speed
    try:
        result = await commands.send(
            CommandAction.SET_FAN, params,
            device_id=req.device_id, issued_by=CommandOrigin.USER,
        )
    except CommandError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return _respond(result, response)


@router.post("/lcd", response_model=CommandResponse, summary="Write to the 16x2 LCD")
async def set_lcd(
    req: LcdCommandRequest, response: Response, commands: Any = Depends(get_commands)
) -> CommandResponse:
    try:
        result = await commands.send(
            CommandAction.SET_LCD, {"line1": req.line1, "line2": req.line2},
            device_id=req.device_id, issued_by=CommandOrigin.USER,
        )
    except CommandError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return _respond(result, response)


@router.post("/command", response_model=CommandResponse, summary="Send any contract action")
async def send_raw(
    req: RawCommandRequest, response: Response, commands: Any = Depends(get_commands)
) -> CommandResponse:
    try:
        result = await commands.send(
            req.action, req.params,
            device_id=req.device_id, issued_by=CommandOrigin.USER,
            wait_for_ack=req.wait_for_ack,
        )
    except CommandError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return _respond(result, response)


@router.get("/history/commands", summary="Recent commands and their acknowledgements")
async def command_history(
    limit: int = Query(default=50, ge=1, le=500), db: Any = Depends(get_db)
) -> dict[str, Any]:
    rows = await db.recent_commands(limit)
    return {"commands": rows, "count": len(rows)}
