"""Sensor readings, history and event log."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from homepilot_contracts import now_ms

from .deps import get_db, get_detector, get_registry, get_telemetry

router = APIRouter(prefix="/api/telemetry", tags=["telemetry"])


@router.get("/latest", summary="Most recent sensor sample across all devices")
async def latest(
    registry: Any = Depends(get_registry), db: Any = Depends(get_db)
) -> dict[str, Any]:
    readings = registry.latest_readings()
    if readings is None:
        # Fall back to history so a gateway restart does not show an empty
        # dashboard while waiting for the next sample.
        row = await db.latest_telemetry()
        if row is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "no telemetry recorded yet -- is a device (or the simulator) running?",
            )
        return {"source": "database", "ts": row["ts"], "readings": row}
    return {
        "source": "live",
        "ts": now_ms(),
        "readings": readings.model_dump(mode="json", exclude_none=True),
    }


@router.get("/history", summary="Telemetry history for charting")
async def history(
    device_id: str | None = Query(default=None),
    hours: float = Query(default=6.0, ge=0.01, le=720),
    limit: int = Query(default=500, ge=1, le=5000),
    db: Any = Depends(get_db),
) -> dict[str, Any]:
    since = now_ms() - int(hours * 3600 * 1000)
    rows = await db.telemetry_history(device_id=device_id, since_ts=since, limit=limit)
    return {"points": rows, "count": len(rows), "since_ts": since, "hours": hours}


@router.get("/events", summary="Event log (presence, anomalies, automations, failures)")
async def events(
    limit: int = Query(default=100, ge=1, le=1000),
    severity: str | None = Query(default=None, pattern="^(info|warning|critical)$"),
    db: Any = Depends(get_db),
) -> dict[str, Any]:
    rows = await db.recent_events(limit=limit, severity=severity)
    return {"events": rows, "count": len(rows)}


@router.get("/stats", summary="Ingest counters and detector status")
async def stats(
    telemetry: Any = Depends(get_telemetry), detector: Any = Depends(get_detector)
) -> dict[str, Any]:
    out = telemetry.stats()
    out["detector"] = detector.stats() if detector is not None else {"ready": False}
    return out
