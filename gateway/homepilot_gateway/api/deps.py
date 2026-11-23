"""Shared FastAPI dependencies.

Services live on ``app.state`` (created once in the lifespan handler) and are
reached through these accessors, so a route never constructs a service and
tests can swap any of them on a single object.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request, status


def _state(request: Request, name: str) -> Any:
    obj = getattr(request.app.state, name, None)
    if obj is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"service '{name}' is not available yet",
        )
    return obj


def get_settings(request: Request) -> Any:
    return _state(request, "settings")


def get_registry(request: Request) -> Any:
    return _state(request, "registry")


def get_db(request: Request) -> Any:
    return _state(request, "db")


def get_bus(request: Request) -> Any:
    return _state(request, "bus")


def get_mqtt(request: Request) -> Any:
    return _state(request, "mqtt")


def get_commands(request: Request) -> Any:
    return _state(request, "commands")


def get_automation(request: Request) -> Any:
    return _state(request, "automation")


def get_telemetry(request: Request) -> Any:
    return _state(request, "telemetry")


def get_detector(request: Request) -> Any:
    return getattr(request.app.state, "detector", None)


def get_agent(request: Request) -> Any:
    agent = getattr(request.app.state, "agent", None)
    if agent is None or not agent.configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Trợ lý AI chưa được cấu hình. Đặt DEEPSEEK_API_KEY trong .env "
                "rồi khởi động lại gateway. Các nút điều khiển thủ công vẫn hoạt động."
            ),
        )
    return agent


def get_stt(request: Request) -> Any:
    stt = getattr(request.app.state, "stt", None)
    if stt is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Dịch vụ nhận dạng giọng nói chưa sẵn sàng.",
        )
    return stt


def get_coreiot(request: Request) -> Any:
    return getattr(request.app.state, "coreiot", None)
