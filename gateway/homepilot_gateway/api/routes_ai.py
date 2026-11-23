"""Chat with the DeepSeek assistant, including the confirmation handshake."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from homepilot_ai.llm import LLMError, LLMNotConfigured
from homepilot_contracts import now_ms

from ..schemas import ChatConfirmRequest, ChatRequest, ChatResponse
from .deps import get_agent, get_db, get_registry, get_settings

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/ai", tags=["ai"])

#: Turns of prior conversation replayed to the model. Enough for "and the fan
#: too" to resolve, small enough to keep latency and token cost predictable.
HISTORY_TURNS = 8


@router.get("/status", summary="Whether the assistant is configured and usable")
async def ai_status(request: Request, settings: Any = Depends(get_settings)) -> dict[str, Any]:
    agent = getattr(request.app.state, "agent", None)
    return {
        "configured": bool(agent and agent.configured),
        "model": agent.model if agent else settings.deepseek_model,
        "base_url": settings.deepseek_base_url,
        "tools": list(request.app.state.tool_registry.names())
        if getattr(request.app.state, "tool_registry", None)
        else [],
        "max_tool_rounds": settings.deepseek_max_tool_rounds,
        "hint": None if (agent and agent.configured) else "Set DEEPSEEK_API_KEY in .env",
    }


@router.post("/chat", response_model=ChatResponse, summary="Send a message to the assistant")
async def chat(
    req: ChatRequest,
    agent: Any = Depends(get_agent),
    db: Any = Depends(get_db),
    registry: Any = Depends(get_registry),
) -> ChatResponse:
    history: list[dict[str, Any]] = []
    if req.use_history:
        rows = await db.chat_history(req.session_id, limit=HISTORY_TURNS * 2)
        # Only plain user/assistant turns: replaying tool-call messages without
        # their matching tool results would make the provider reject the request.
        history = [
            {"role": r["role"], "content": r["content"]}
            for r in rows
            if r["role"] in ("user", "assistant") and r["content"]
        ]

    controller = registry.primary_controller()
    try:
        reply = await agent.chat(
            req.message,
            history=history,
            device_hint=controller.device_id if controller else None,
        )
    except LLMNotConfigured as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except LLMError as exc:
        log.warning("chat failed: %s", exc)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc

    await db.add_chat_message(req.session_id, now_ms(), "user", req.message)
    await db.add_chat_message(
        req.session_id, now_ms(), "assistant", reply.text,
        tools=[t.to_dict() for t in reply.tool_calls],
    )
    return ChatResponse(**reply.to_dict())


@router.post("/chat/confirm", summary="Approve a pending confirmation-gated tool call")
async def confirm(
    req: ChatConfirmRequest, agent: Any = Depends(get_agent), db: Any = Depends(get_db)
) -> dict[str, Any]:
    from homepilot_ai.llm.tools import CONFIRMATION_REQUIRED

    if req.tool not in CONFIRMATION_REQUIRED:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"tool {req.tool!r} does not use the confirmation flow",
        )
    result = await agent.confirm_tool(req.tool, req.arguments)
    if "error" in result:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, result["error"])

    await db.add_chat_message(
        req.session_id, now_ms(), "assistant",
        f"Đã xác nhận và thực hiện: {req.tool}", tools=[{"name": req.tool, "result": result}],
    )
    return {"confirmed": True, "tool": req.tool, "result": result}


@router.get("/history", summary="Chat history for a session")
async def history(
    session_id: str = Query(default="default"),
    limit: int = Query(default=50, ge=1, le=500),
    db: Any = Depends(get_db),
) -> dict[str, Any]:
    rows = await db.chat_history(session_id, limit)
    return {"messages": rows, "count": len(rows), "session_id": session_id}


@router.delete("/history", summary="Clear a chat session")
async def clear(session_id: str = Query(default="default"), db: Any = Depends(get_db)) -> dict[str, Any]:
    await db.clear_chat(session_id)
    return {"cleared": True, "session_id": session_id}


@router.get("/tools", summary="Tool specs exactly as sent to the model")
async def tools(request: Request) -> dict[str, Any]:
    reg = getattr(request.app.state, "tool_registry", None)
    if reg is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "tool registry not ready")
    return {"tools": reg.specs(), "count": len(reg.names())}
