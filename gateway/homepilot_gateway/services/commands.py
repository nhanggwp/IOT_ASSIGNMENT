"""Validate, dispatch and track device commands.

Every actuator change in the system -- from the dashboard, the LLM, an
automation rule or a CoreIOT RPC -- funnels through :meth:`CommandService.send`.
That gives one place to validate parameters, one place to persist an audit
trail, and one place that knows whether the device actually did the thing.

The contract is *acknowledge or admit failure*: ``send`` waits for the device's
ack and reports ``timeout`` when none arrives. The UI therefore never shows a
light as on just because a command was published.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from homepilot_contracts import (
    AckMessage,
    AckStatus,
    CommandAction,
    CommandMessage,
    CommandOrigin,
    ContractError,
    now_ms,
    topics,
)
from pydantic import ValidationError

from ..bus import EventBus
from ..db import Database
from ..mqtt.client import MqttBridge
from ..registry import DeviceRegistry

log = logging.getLogger(__name__)


class CommandError(Exception):
    """Raised when a command cannot be built or dispatched."""


@dataclass(slots=True)
class CommandResult:
    """Outcome of one dispatched command."""

    command_id: str
    device_id: str
    action: str
    params: dict[str, Any]
    status: str
    error: str | None = None
    latency_ms: int | None = None
    acknowledged: bool = False

    @property
    def ok(self) -> bool:
        return self.status in (AckStatus.APPLIED.value, AckStatus.ACCEPTED.value, AckStatus.DUPLICATE.value)

    def to_dict(self) -> dict[str, Any]:
        return {
            "command_id": self.command_id,
            "device_id": self.device_id,
            "action": self.action,
            "params": self.params,
            "status": self.status,
            "error": self.error,
            "latency_ms": self.latency_ms,
            "acknowledged": self.acknowledged,
            "ok": self.ok,
        }


class CommandService:
    def __init__(
        self,
        *,
        mqtt: MqttBridge,
        registry: DeviceRegistry,
        db: Database,
        bus: EventBus,
        default_device_id: str,
        timeout_s: float = 6.0,
    ) -> None:
        self._mqtt = mqtt
        self._registry = registry
        self._db = db
        self._bus = bus
        self._default_device_id = default_device_id
        self._timeout_s = timeout_s
        self._pending: dict[str, asyncio.Future[AckMessage]] = {}
        self._seq = 0

    # ----------------------------------------------------------- targeting --
    def resolve_device(self, device_id: str | None = None) -> str:
        """Pick the device a command should go to.

        An explicit id always wins. Otherwise prefer a known controller, and
        fall back to the configured default so a command issued before any
        device has announced itself is still addressed sensibly (the device
        will pick it up from its targeted topic once it connects).
        """
        if device_id:
            return device_id
        rec = self._registry.primary_controller(self._default_device_id)
        return rec.device_id if rec else self._default_device_id

    # ------------------------------------------------------------- building --
    def build(
        self,
        action: CommandAction | str,
        params: dict[str, Any] | None = None,
        *,
        device_id: str | None = None,
        issued_by: CommandOrigin | str = CommandOrigin.USER,
        ttl_s: float | None = 30.0,
    ) -> CommandMessage:
        """Build a validated :class:`CommandMessage` or raise :class:`CommandError`."""
        try:
            act = CommandAction(action)
        except ValueError as exc:
            raise CommandError(
                f"unknown action {action!r}; expected one of "
                f"{', '.join(a.value for a in CommandAction)}"
            ) from exc
        try:
            origin = CommandOrigin(issued_by)
        except ValueError:
            origin = CommandOrigin.USER

        self._seq += 1
        msg = CommandMessage(
            device_id=self.resolve_device(device_id),
            action=act,
            params=params or {},
            issued_by=origin,
            seq=self._seq,
            expires_at=int(now_ms() + ttl_s * 1000) if ttl_s else None,
        )
        # Validate params against the schema registered for this action, so a
        # malformed LLM tool-call is rejected here rather than on the device.
        try:
            msg.typed_params()
        except (ValidationError, ContractError) as exc:
            raise CommandError(f"invalid params for {act.value}: {_terse(exc)}") from exc
        return msg

    # ------------------------------------------------------------ dispatch --
    async def send(
        self,
        action: CommandAction | str,
        params: dict[str, Any] | None = None,
        *,
        device_id: str | None = None,
        issued_by: CommandOrigin | str = CommandOrigin.USER,
        wait_for_ack: bool = True,
        timeout_s: float | None = None,
    ) -> CommandResult:
        """Publish a command and (by default) wait for the device's ack."""
        msg = self.build(action, params, device_id=device_id, issued_by=issued_by)
        return await self.dispatch(msg, wait_for_ack=wait_for_ack, timeout_s=timeout_s)

    async def dispatch(
        self, msg: CommandMessage, *, wait_for_ack: bool = True, timeout_s: float | None = None
    ) -> CommandResult:
        timeout = timeout_s if timeout_s is not None else self._timeout_s
        result = CommandResult(
            command_id=msg.command_id,
            device_id=msg.device_id,
            action=msg.action.value,
            params=msg.params,
            status="pending",
        )

        await self._db.record_command(
            msg.command_id, msg.device_id, msg.action.value, msg.params,
            msg.issued_by.value, msg.ts,
        )

        fut: asyncio.Future[AckMessage] | None = None
        if wait_for_ack:
            fut = asyncio.get_running_loop().create_future()
            self._pending[msg.command_id] = fut

        published = self._mqtt.publish(topics.command_topic(msg.device_id), msg, qos=1)
        if not published:
            self._pending.pop(msg.command_id, None)
            result.status = "transport_error"
            result.error = "MQTT publish failed (broker unreachable?)"
            await self._db.record_ack(msg.command_id, result.status, now_ms(), result.error)
            self._bus.emit("command_failed", **result.to_dict())
            return result

        log.info(
            "command %s -> %s action=%s params=%s by=%s",
            msg.command_id[:8], msg.device_id, msg.action.value, msg.params, msg.issued_by.value,
        )
        self._bus.emit("command_sent", **result.to_dict())

        if fut is None:
            result.status = "sent"
            return result

        try:
            ack = await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            result.status = "timeout"
            result.error = f"no acknowledgement from {msg.device_id} within {timeout:.1f}s"
            log.warning("command %s timed out", msg.command_id[:8])
            await self._db.record_ack(msg.command_id, result.status, now_ms(), result.error)
            await self._db.add_event(
                now_ms(), "command_timeout", result.error,
                severity="warning", device_id=msg.device_id,
                data={"command_id": msg.command_id, "action": msg.action.value},
            )
            # A node that never publishes unasked has no other liveness
            # signal: being asked and saying nothing is the signal.
            self._registry.mark_unresponsive(msg.device_id)
            self._bus.emit("command_timeout", **result.to_dict())
            return result
        finally:
            self._pending.pop(msg.command_id, None)

        result.status = ack.status.value
        result.error = ack.error
        result.latency_ms = ack.latency_ms if ack.latency_ms is not None else max(0, ack.ts - msg.ts)
        result.acknowledged = True
        self._bus.emit("command_acked", **result.to_dict())
        return result

    # ------------------------------------------------------- ack ingestion --
    async def handle_ack(self, ack: AckMessage) -> None:
        """Called by the MQTT bridge for every inbound ack."""
        self._registry.apply_ack(ack)
        await self._db.record_ack(
            ack.command_id, ack.status.value, ack.ts, ack.error, ack.latency_ms
        )
        fut = self._pending.get(ack.command_id)
        if fut is not None and not fut.done():
            fut.set_result(ack)
        else:
            # Unsolicited ack: a retried delivery, or a command issued by
            # another gateway instance. Still worth surfacing to the UI.
            log.debug("ack for untracked command %s (%s)", ack.command_id[:8], ack.status.value)
            self._bus.emit(
                "command_acked",
                command_id=ack.command_id, device_id=ack.device_id,
                status=ack.status.value, error=ack.error, acknowledged=True,
            )
        if ack.status in (AckStatus.REJECTED, AckStatus.ERROR):
            await self._db.add_event(
                ack.ts, "command_rejected", ack.error or "device rejected command",
                severity="warning", device_id=ack.device_id,
                data={"command_id": ack.command_id, "status": ack.status.value},
            )

    @property
    def pending_count(self) -> int:
        return len(self._pending)


def _terse(exc: Exception) -> str:
    """Collapse a pydantic ValidationError into a one-line, user-facing message."""
    if isinstance(exc, ValidationError):
        parts = []
        for err in exc.errors()[:3]:
            loc = ".".join(str(p) for p in err.get("loc", ())) or "params"
            parts.append(f"{loc}: {err.get('msg', 'invalid')}")
        return "; ".join(parts)
    return str(exc).split("\n")[0]
