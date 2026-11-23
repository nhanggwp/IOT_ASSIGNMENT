"""SQLite persistence for telemetry, commands, events, automations and chat.

Chosen over an ORM deliberately: the gateway runs on a laptop or an SBC next
to the devices, the schema is small and stable, and ``aiosqlite`` keeps every
query off the event loop's thread without pulling in a migration stack.

Concurrency notes
-----------------
* WAL journalling lets the telemetry writer and the API readers proceed
  without blocking each other.
* A single shared connection is used behind an ``asyncio.Lock``; SQLite
  serialises writes anyway, and this avoids per-request connection churn.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import aiosqlite

log = logging.getLogger(__name__)

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS telemetry (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id     TEXT    NOT NULL,
    ts            INTEGER NOT NULL,
    temperature_c REAL,
    humidity_pct  REAL,
    light_raw     INTEGER,
    light_lux_est REAL,
    motion        INTEGER,
    mode          TEXT    NOT NULL DEFAULT 'mock'
);
CREATE INDEX IF NOT EXISTS idx_telemetry_ts        ON telemetry(ts DESC);
CREATE INDEX IF NOT EXISTS idx_telemetry_device_ts ON telemetry(device_id, ts DESC);

CREATE TABLE IF NOT EXISTS commands (
    command_id  TEXT PRIMARY KEY,
    device_id   TEXT    NOT NULL,
    action      TEXT    NOT NULL,
    params_json TEXT    NOT NULL DEFAULT '{}',
    issued_by   TEXT    NOT NULL DEFAULT 'user',
    created_ts  INTEGER NOT NULL,
    ack_status  TEXT,
    ack_ts      INTEGER,
    error       TEXT,
    latency_ms  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_commands_created ON commands(created_ts DESC);

CREATE TABLE IF NOT EXISTS events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        INTEGER NOT NULL,
    type      TEXT    NOT NULL,
    severity  TEXT    NOT NULL DEFAULT 'info',
    device_id TEXT,
    message   TEXT    NOT NULL DEFAULT '',
    data_json TEXT    NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts DESC);

CREATE TABLE IF NOT EXISTS automations (
    id             TEXT PRIMARY KEY,
    name           TEXT    NOT NULL,
    description    TEXT    NOT NULL DEFAULT '',
    enabled        INTEGER NOT NULL DEFAULT 1,
    condition_json TEXT    NOT NULL,
    action_json    TEXT    NOT NULL,
    created_at     INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL,
    last_fired_at  INTEGER,
    fire_count     INTEGER NOT NULL DEFAULT 0,
    source         TEXT    NOT NULL DEFAULT 'user'
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT    NOT NULL DEFAULT 'default',
    ts         INTEGER NOT NULL,
    role       TEXT    NOT NULL,
    content    TEXT    NOT NULL DEFAULT '',
    tools_json TEXT    NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_chat_session ON chat_messages(session_id, ts);
"""


class Database:
    """Thin async wrapper around one SQLite connection."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------- lifecycle --
    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()
        log.info("sqlite ready at %s", self.path)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database.connect() has not been awaited")
        return self._conn

    # ----------------------------------------------------------------- core --
    async def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        async with self._lock:
            await self.conn.execute(sql, params)
            await self.conn.commit()

    async def fetch_all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        async with self.conn.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def fetch_one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        async with self.conn.execute(sql, params) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    # ------------------------------------------------------------ telemetry --
    async def insert_telemetry(
        self,
        device_id: str,
        ts: int,
        *,
        temperature_c: float | None = None,
        humidity_pct: float | None = None,
        light_raw: int | None = None,
        light_lux_est: float | None = None,
        motion: bool | None = None,
        mode: str = "mock",
    ) -> None:
        await self.execute(
            """INSERT INTO telemetry
               (device_id, ts, temperature_c, humidity_pct, light_raw, light_lux_est, motion, mode)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                device_id,
                ts,
                temperature_c,
                humidity_pct,
                light_raw,
                light_lux_est,
                None if motion is None else int(motion),
                mode,
            ),
        )

    async def telemetry_history(
        self, *, device_id: str | None = None, since_ts: int | None = None, limit: int = 500
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM telemetry WHERE 1=1"
        params: list[Any] = []
        if device_id:
            sql += " AND device_id = ?"
            params.append(device_id)
        if since_ts is not None:
            sql += " AND ts >= ?"
            params.append(since_ts)
        sql += " ORDER BY ts DESC LIMIT ?"
        params.append(limit)
        rows = await self.fetch_all(sql, params)
        for r in rows:
            if r.get("motion") is not None:
                r["motion"] = bool(r["motion"])
        return list(reversed(rows))

    async def latest_telemetry(self, device_id: str | None = None) -> dict[str, Any] | None:
        rows = await self.telemetry_history(device_id=device_id, limit=1)
        return rows[-1] if rows else None

    async def prune_telemetry(self, older_than_ts: int) -> int:
        async with self._lock:
            cur = await self.conn.execute("DELETE FROM telemetry WHERE ts < ?", (older_than_ts,))
            await self.conn.commit()
            return cur.rowcount or 0

    # ------------------------------------------------------------- commands --
    async def record_command(
        self, command_id: str, device_id: str, action: str, params: dict[str, Any],
        issued_by: str, created_ts: int,
    ) -> None:
        await self.execute(
            """INSERT OR REPLACE INTO commands
               (command_id, device_id, action, params_json, issued_by, created_ts)
               VALUES (?,?,?,?,?,?)""",
            (command_id, device_id, action, json.dumps(params), issued_by, created_ts),
        )

    async def record_ack(
        self, command_id: str, status: str, ack_ts: int,
        error: str | None = None, latency_ms: int | None = None,
    ) -> None:
        await self.execute(
            """UPDATE commands SET ack_status=?, ack_ts=?, error=?, latency_ms=?
               WHERE command_id=?""",
            (status, ack_ts, error, latency_ms, command_id),
        )

    async def recent_commands(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = await self.fetch_all(
            "SELECT * FROM commands ORDER BY created_ts DESC LIMIT ?", (limit,)
        )
        for r in rows:
            r["params"] = json.loads(r.pop("params_json") or "{}")
        return rows

    # --------------------------------------------------------------- events --
    async def add_event(
        self, ts: int, type_: str, message: str, *,
        severity: str = "info", device_id: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        await self.execute(
            "INSERT INTO events (ts, type, severity, device_id, message, data_json) VALUES (?,?,?,?,?,?)",
            (ts, type_, severity, device_id, message, json.dumps(data or {})),
        )

    async def recent_events(self, limit: int = 100, severity: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM events"
        params: list[Any] = []
        if severity:
            sql += " WHERE severity = ?"
            params.append(severity)
        sql += " ORDER BY ts DESC LIMIT ?"
        params.append(limit)
        rows = await self.fetch_all(sql, params)
        for r in rows:
            r["data"] = json.loads(r.pop("data_json") or "{}")
        return rows

    # ---------------------------------------------------------- automations --
    async def upsert_automation(self, rec: dict[str, Any]) -> None:
        await self.execute(
            """INSERT INTO automations
               (id, name, description, enabled, condition_json, action_json,
                created_at, updated_at, last_fired_at, fire_count, source)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                 name=excluded.name, description=excluded.description,
                 enabled=excluded.enabled, condition_json=excluded.condition_json,
                 action_json=excluded.action_json, updated_at=excluded.updated_at""",
            (
                rec["id"], rec["name"], rec.get("description", ""), int(rec.get("enabled", True)),
                json.dumps(rec["condition"]), json.dumps(rec["action"]),
                rec["created_at"], rec["updated_at"], rec.get("last_fired_at"),
                rec.get("fire_count", 0), rec.get("source", "user"),
            ),
        )

    async def list_automations(self) -> list[dict[str, Any]]:
        rows = await self.fetch_all("SELECT * FROM automations ORDER BY created_at ASC")
        return [self._row_to_automation(r) for r in rows]

    async def get_automation(self, automation_id: str) -> dict[str, Any] | None:
        row = await self.fetch_one("SELECT * FROM automations WHERE id = ?", (automation_id,))
        return self._row_to_automation(row) if row else None

    async def delete_automation(self, automation_id: str) -> bool:
        async with self._lock:
            cur = await self.conn.execute("DELETE FROM automations WHERE id = ?", (automation_id,))
            await self.conn.commit()
            return (cur.rowcount or 0) > 0

    async def mark_automation_fired(self, automation_id: str, ts: int) -> None:
        await self.execute(
            "UPDATE automations SET last_fired_at=?, fire_count=fire_count+1 WHERE id=?",
            (ts, automation_id),
        )

    async def set_automation_enabled(self, automation_id: str, enabled: bool, ts: int) -> bool:
        async with self._lock:
            cur = await self.conn.execute(
                "UPDATE automations SET enabled=?, updated_at=? WHERE id=?",
                (int(enabled), ts, automation_id),
            )
            await self.conn.commit()
            return (cur.rowcount or 0) > 0

    @staticmethod
    def _row_to_automation(r: dict[str, Any]) -> dict[str, Any]:
        r = dict(r)
        r["enabled"] = bool(r["enabled"])
        r["condition"] = json.loads(r.pop("condition_json"))
        r["action"] = json.loads(r.pop("action_json"))
        return r

    # ----------------------------------------------------------------- chat --
    async def add_chat_message(
        self, session_id: str, ts: int, role: str, content: str,
        tools: Iterable[dict[str, Any]] | None = None,
    ) -> None:
        await self.execute(
            "INSERT INTO chat_messages (session_id, ts, role, content, tools_json) VALUES (?,?,?,?,?)",
            (session_id, ts, role, content, json.dumps(list(tools or []))),
        )

    async def chat_history(self, session_id: str = "default", limit: int = 50) -> list[dict[str, Any]]:
        rows = await self.fetch_all(
            "SELECT * FROM chat_messages WHERE session_id=? ORDER BY ts DESC, id DESC LIMIT ?",
            (session_id, limit),
        )
        for r in rows:
            r["tools"] = json.loads(r.pop("tools_json") or "[]")
        return list(reversed(rows))

    async def clear_chat(self, session_id: str = "default") -> None:
        await self.execute("DELETE FROM chat_messages WHERE session_id = ?", (session_id,))
