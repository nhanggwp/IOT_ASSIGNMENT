"""Health, mode and diagnostics.

``/health`` reports ``degraded`` rather than failing when a dependency is
down, because the gateway is still useful without the broker (history, rules)
and an operator needs to see *which* part is unhappy.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Request

from ..schemas import HealthResponse
from .deps import get_commands, get_registry, get_settings

router = APIRouter(prefix="/api/system", tags=["system"])
_STARTED = time.monotonic()


@router.get("/health", response_model=HealthResponse, summary="Service health")
async def health(
    request: Request,
    settings: Any = Depends(get_settings),
    registry: Any = Depends(get_registry),
    commands: Any = Depends(get_commands),
) -> HealthResponse:
    app = request.app
    mqtt_stats = app.state.mqtt.stats()
    devices = registry.as_list()
    online = sum(1 for d in devices if d["online"])

    agent = getattr(app.state, "agent", None)
    stt = getattr(app.state, "stt", None)
    detector = getattr(app.state, "detector", None)
    coreiot = getattr(app.state, "coreiot", None)

    services = {
        "mqtt": mqtt_stats["connected"],
        "database": getattr(app.state, "db", None) is not None,
        "llm": {
            "configured": bool(agent and agent.configured),
            "model": agent.model if agent else None,
        },
        "stt": stt.status() if stt is not None else {"available": False},
        "anomaly_detection": detector.stats() if detector is not None else {"ready": False},
        "coreiot": coreiot.status() if coreiot is not None else {"configured": False},
        "automation": {"enabled": settings.automation_enabled},
        "pending_commands": commands.pending_count,
        "websocket_clients": app.state.bus.subscriber_count,
    }
    # The broker is the only hard dependency: without it no command can reach a
    # device and no telemetry arrives.
    status = "ok" if mqtt_stats["connected"] else "degraded"

    return HealthResponse(
        status=status,
        mock_mode=settings.mock_mode,
        version=app.version,
        uptime_s=round(time.monotonic() - _STARTED, 1),
        mqtt=mqtt_stats,
        devices={"known": len(devices), "online": online, "list": devices},
        services=services,
    )


@router.get("/mode", summary="Which world the gateway is talking to")
async def mode(settings: Any = Depends(get_settings), registry: Any = Depends(get_registry)) -> dict[str, Any]:
    devices = registry.as_list()
    return {
        "mock_mode": settings.mock_mode,
        "label": "SIMULATION" if settings.mock_mode else "HARDWARE",
        "description": (
            "Telemetry comes from the virtual ESP32; the MQTT contract and all "
            "gateway logic are identical to hardware mode."
            if settings.mock_mode
            else "Telemetry comes from real ESP32 devices over MQTT."
        ),
        "device_modes": {d["device_id"]: d["mode"] for d in devices},
    }


@router.get("/config", summary="Non-secret effective configuration")
async def config(settings: Any = Depends(get_settings)) -> dict[str, Any]:
    # Secrets are reported as booleans only -- never echo a key back over HTTP.
    return {
        "mock_mode": settings.mock_mode,
        "environment": settings.environment,
        "mqtt": {"host": settings.mqtt_host, "port": settings.mqtt_port, "tls": settings.mqtt_tls},
        "devices": {
            "controller": settings.controller_device_id,
            "sensor": settings.sensor_device_id,
            "command_timeout_s": settings.command_timeout_s,
            "offline_after_s": settings.device_offline_after_s,
        },
        "llm": {
            "model": settings.deepseek_model,
            "base_url": settings.deepseek_base_url,
            "api_key_configured": settings.deepseek_configured,
            "max_tool_rounds": settings.deepseek_max_tool_rounds,
        },
        "stt": {"enabled": settings.stt_enabled, "model": settings.stt_model},
        "anomaly": {"enabled": settings.anomaly_enabled, "model_path": str(settings.anomaly_model_path)},
        "coreiot": {
            "enabled": settings.coreiot_enabled,
            "host": settings.coreiot_host,
            "token_configured": settings.coreiot_configured,
        },
        "automation": {
            "enabled": settings.automation_enabled,
            "min_retrigger_s": settings.automation_min_retrigger_s,
        },
    }
