"""Pydantic request/response models for the gateway's REST API.

Separate from ``homepilot_contracts``: that package is the *device* contract
and must stay stable for the firmware, while these shapes serve the dashboard
and may change with the UI.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


# ------------------------------------------------------------------ control --
class LightCommandRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: Literal["on", "off"]
    color: str | dict[str, int] | None = Field(
        default=None, description="'#rrggbb', a Vietnamese colour name, or {r,g,b}"
    )
    brightness: int | None = Field(default=None, ge=0, le=100)
    device_id: str | None = None


class FanCommandRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: Literal["on", "off"]
    speed: int | None = Field(default=None, ge=0, le=100)
    device_id: str | None = None


class LcdCommandRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line1: str = Field(default="", max_length=16)
    line2: str = Field(default="", max_length=16)
    device_id: str | None = None


class RawCommandRequest(BaseModel):
    """Escape hatch for actions without a dedicated endpoint (identify, reboot)."""

    model_config = ConfigDict(extra="forbid")

    action: str
    params: dict[str, Any] = Field(default_factory=dict)
    device_id: str | None = None
    wait_for_ack: bool = True


class CommandResponse(BaseModel):
    command_id: str
    device_id: str
    action: str
    params: dict[str, Any]
    status: str
    ok: bool
    acknowledged: bool
    error: str | None = None
    latency_ms: int | None = None


# --------------------------------------------------------------- automation --
class AutomationCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="", max_length=120)
    description: str = ""
    condition: dict[str, Any]
    action: dict[str, Any] | list[dict[str, Any]]
    enabled: bool = True


class AutomationToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


# --------------------------------------------------------------------- chat --
class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=4000)
    session_id: str = "default"
    use_history: bool = True


class ChatConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str
    arguments: dict[str, Any]
    session_id: str = "default"


class ChatResponse(BaseModel):
    text: str
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    pending_confirmation: dict[str, Any] | None = None
    rounds: int = 0
    truncated: bool = False
    usage: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------- stt --
class TranscriptionResponse(BaseModel):
    text: str
    language: str
    duration_s: float | None = None
    model: str
    engine: str
    confidence: float | None = None


# ------------------------------------------------------------------- system --
class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    mock_mode: bool
    version: str
    uptime_s: float
    mqtt: dict[str, Any]
    devices: dict[str, Any]
    services: dict[str, Any]
