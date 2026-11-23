"""Serialisation helpers shared by the gateway, the simulator and the tests.

Keeping encode/decode in one place means a malformed payload is rejected
identically everywhere, and the ``schema`` field is always honoured.
"""

from __future__ import annotations

import json
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from .models import SCHEMA_REGISTRY

M = TypeVar("M", bound=BaseModel)


class ContractError(ValueError):
    """Raised when a payload is not valid for the HomePilot contract."""


def encode(message: BaseModel) -> bytes:
    """Serialise a contract model to compact UTF-8 JSON for MQTT.

    ``by_alias=True`` is essential: the wire field is ``schema`` while the
    Python attribute is ``schema_`` (``schema`` shadows a BaseModel member).
    """
    return message.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8")


def encode_str(message: BaseModel) -> str:
    return message.model_dump_json(by_alias=True, exclude_none=True)


def decode_as(payload: bytes | str, model: type[M]) -> M:
    """Decode ``payload`` into ``model``, raising :class:`ContractError` on failure."""
    try:
        return model.model_validate_json(
            payload if isinstance(payload, (bytes, bytearray)) else payload.encode("utf-8")
        )
    except ValidationError as exc:
        raise ContractError(f"payload is not a valid {model.__name__}: {exc}") from exc
    except (ValueError, TypeError) as exc:
        raise ContractError(f"payload is not valid JSON: {exc}") from exc


def decode(payload: bytes | str) -> BaseModel:
    """Decode a payload by reading its ``schema`` field and dispatching.

    Used by diagnostic tooling and the MQTT sniffer; the gateway prefers
    :func:`decode_as` because it already knows what a topic should carry.
    """
    try:
        raw: Any = json.loads(payload)
    except (ValueError, TypeError) as exc:
        raise ContractError(f"payload is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ContractError("payload must be a JSON object")
    schema = raw.get("schema")
    if not schema:
        raise ContractError("payload is missing the required 'schema' field")
    model = SCHEMA_REGISTRY.get(schema)
    if model is None:
        raise ContractError(f"unknown schema {schema!r}")
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        raise ContractError(f"payload is not a valid {schema}: {exc}") from exc
