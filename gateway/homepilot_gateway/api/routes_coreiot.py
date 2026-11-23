"""CoreIOT bridge status and a local RPC simulator.

``/rpc/simulate`` executes an RPC exactly as the real bridge would, without a
CoreIOT connection. It is how the RPC mapping is tested and demonstrated while
the platform integration is unverified -- and it is explicit about being a
local simulation, so the output is never mistaken for a live round-trip.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from .deps import get_settings

router = APIRouter(prefix="/api/coreiot", tags=["coreiot"])


class RpcSimulateRequest(BaseModel):
    method: str = Field(examples=["setFanState", "getValue"])
    params: dict[str, Any] | bool | str | int = Field(default_factory=dict)


@router.get("/status", summary="CoreIOT bridge state (honest about verification)")
async def coreiot_status(request: Request, settings: Any = Depends(get_settings)) -> dict[str, Any]:
    client = getattr(request.app.state, "coreiot", None)
    if client is None:
        return {
            "enabled": settings.coreiot_enabled,
            "configured": settings.coreiot_configured,
            "connected": False,
            "verified_against_live_platform": False,
            "note": (
                "CoreIOT bridge is not running. Set COREIOT_ENABLED=true and "
                "COREIOT_ACCESS_TOKEN in .env, then restart. See docs/COREIOT_SETUP.md."
            ),
        }
    return client.status()


@router.post("/rpc/simulate", summary="Run a CoreIOT RPC locally (no platform connection)")
async def simulate_rpc(req: RpcSimulateRequest, request: Request) -> dict[str, Any]:
    bridge = getattr(request.app.state, "coreiot_bridge", None)
    if bridge is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "CoreIOT bridge not initialised")
    params = req.params if isinstance(req.params, dict) else {"value": req.params}
    result = await bridge.handle_rpc(req.method, params)
    return {
        "simulated": True,
        "note": "Executed locally by the gateway. No CoreIOT connection was used.",
        "method": req.method,
        "params": params,
        "result": result,
    }
