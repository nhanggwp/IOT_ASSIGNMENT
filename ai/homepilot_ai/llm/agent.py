"""DeepSeek agent with multi-round tool calling.

DeepSeek exposes an OpenAI-compatible ``/chat/completions`` endpoint, so the
loop is the standard one: send the conversation plus tool specs, and if the
reply contains ``tool_calls``, execute them, append the results as ``role:
tool`` messages, and go again until the model answers in prose or the round
budget runs out.

Three things here are deliberate:

* **The round budget is hard.** A model that keeps calling tools would
  otherwise spend money and latency without bound; on exhaustion the agent
  returns what it has plus an explicit note, rather than looping.

* **Tool failures are fed back, not raised.** An invalid argument comes back
  to the model as a ``tool`` message containing the error so it can correct
  itself on the next round -- which is how a wrong colour name or a bad metric
  gets fixed without the user seeing a stack trace.

* **Confirmation-gated tools suspend the loop.** When a tool returns
  ``confirmation_required`` the agent finishes the round and surfaces the
  pending action to the caller; nothing persistent happens until the user says
  yes and the caller re-runs that single tool with ``confirmed=True``.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from .prompts import build_system_prompt
from .tools import ToolRegistry

log = logging.getLogger("homepilot.llm")


class LLMNotConfigured(RuntimeError):
    """Raised when no API key is configured."""


class LLMError(RuntimeError):
    """Raised when the provider returns an error or an unusable response."""


@dataclass
class ToolCallRecord:
    """One executed tool call, surfaced to the UI for transparency."""

    name: str
    arguments: dict[str, Any]
    result: dict[str, Any]
    duration_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "arguments": self.arguments,
            "result": self.result,
            "duration_ms": self.duration_ms,
        }


@dataclass
class AgentReply:
    text: str
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    pending_confirmation: dict[str, Any] | None = None
    rounds: int = 0
    usage: dict[str, Any] = field(default_factory=dict)
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "tool_calls": [t.to_dict() for t in self.tool_calls],
            "pending_confirmation": self.pending_confirmation,
            "rounds": self.rounds,
            "usage": self.usage,
            "truncated": self.truncated,
        }


class DeepSeekAgent:
    """Chat agent over the DeepSeek API with HomePilot tools bound."""

    def __init__(
        self,
        *,
        api_key: str,
        tools: ToolRegistry,
        base_url: str = "https://api.deepseek.com",
        model: str = "deepseek-chat",
        timeout_s: float = 60.0,
        max_tool_rounds: int = 6,
        temperature: float = 0.3,
        mock_mode: bool = True,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self._tools = tools
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._timeout_s = timeout_s
        self._max_rounds = max_tool_rounds
        self._temperature = temperature
        self._mock_mode = mock_mode
        self._client = client
        self._owns_client = client is None

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    @property
    def model(self) -> str:
        return self._model

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout_s)
        return self._client

    # ------------------------------------------------------------- public --
    async def chat(
        self,
        user_message: str,
        *,
        history: list[dict[str, Any]] | None = None,
        device_hint: str | None = None,
    ) -> AgentReply:
        """Run one user turn to completion, executing tools as the model asks."""
        if not self.configured:
            raise LLMNotConfigured(
                "DEEPSEEK_API_KEY is not set. Set it in .env to enable the assistant; "
                "the dashboard's manual controls work without it."
            )

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": build_system_prompt(
                mock_mode=self._mock_mode, device_hint=device_hint
            )}
        ]
        messages.extend(history or [])
        messages.append({"role": "user", "content": user_message})

        reply = AgentReply(text="")
        specs = self._tools.specs()

        for round_no in range(1, self._max_rounds + 1):
            reply.rounds = round_no
            data = await self._completion(messages, specs)
            choice = data["choices"][0]
            msg = choice["message"]
            if usage := data.get("usage"):
                reply.usage = usage

            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                reply.text = (msg.get("content") or "").strip() or self._fallback_text(reply)
                return reply

            # Echo the assistant's tool-call message back verbatim: the API
            # requires every tool result to follow the call that requested it.
            messages.append(
                {
                    "role": "assistant",
                    "content": msg.get("content") or "",
                    "tool_calls": tool_calls,
                }
            )

            for call in tool_calls:
                record, pending = await self._run_tool(call)
                reply.tool_calls.append(record)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id", ""),
                        "content": json.dumps(record.result, ensure_ascii=False),
                    }
                )
                if pending is not None:
                    reply.pending_confirmation = pending

        # Round budget exhausted: ask for a plain-language wrap-up without tools.
        reply.truncated = True
        log.warning("llm: tool-call budget (%d rounds) exhausted", self._max_rounds)
        try:
            data = await self._completion(
                messages
                + [
                    {
                        "role": "user",
                        "content": "Hãy tóm tắt kết quả cho tôi bằng tiếng Việt, không gọi thêm tool.",
                    }
                ],
                tools=None,
            )
            reply.text = (
                data["choices"][0]["message"].get("content") or ""
            ).strip() or self._fallback_text(reply)
        except LLMError:
            reply.text = (
                "Mình đã thực hiện một số thao tác nhưng chưa tổng hợp được kết quả. "
                "Bạn kiểm tra lại trạng thái thiết bị trên bảng điều khiển nhé."
            )
        return reply

    @staticmethod
    def _fallback_text(reply: AgentReply) -> str:
        """Something to say when the model returns empty content.

        A turn must never surface an empty bubble: the model occasionally stops
        with no content after a tool call, and the user still needs to know
        whether their request took effect. Phrased from what the tools actually
        reported, never from an assumption that the command succeeded.
        """
        if not reply.tool_calls:
            return "Mình chưa hiểu rõ yêu cầu. Bạn nói lại giúp mình nhé?"
        acked = [c for c in reply.tool_calls if c.result.get("acknowledged") is True]
        failed = [
            c for c in reply.tool_calls
            if "error" in c.result or c.result.get("acknowledged") is False
        ]
        if failed and not acked:
            return (
                "Mình đã gửi lệnh nhưng thiết bị chưa xác nhận. "
                "Bạn kiểm tra lại trạng thái trên bảng điều khiển nhé."
            )
        if acked:
            names = ", ".join(sorted({c.name for c in acked}))
            return f"Mình đã thực hiện xong ({names})."
        names = ", ".join(sorted({c.name for c in reply.tool_calls}))
        return f"Mình đã kiểm tra ({names}) nhưng chưa tổng hợp được câu trả lời."

    async def confirm_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Execute a confirmation-gated tool after the user has agreed."""
        log.info("llm: user confirmed %s(%s)", name, arguments)
        return await self._tools.call(name, arguments, confirmed=True)

    # ------------------------------------------------------------ internals --
    async def _run_tool(self, call: dict[str, Any]) -> tuple[ToolCallRecord, dict[str, Any] | None]:
        fn = call.get("function", {})
        name = fn.get("name", "")
        raw_args = fn.get("arguments") or "{}"
        try:
            arguments = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
        except json.JSONDecodeError:
            arguments = {}
            result = {"error": f"arguments were not valid JSON: {raw_args[:200]}"}
            return ToolCallRecord(name, arguments, result, 0), None

        started = time.perf_counter()
        result = await self._tools.call(name, arguments)
        duration = int((time.perf_counter() - started) * 1000)
        log.info("llm tool %s(%s) -> %s in %dms", name, arguments, _brief(result), duration)

        pending = None
        if result.get("status") == "confirmation_required":
            pending = {"tool": name, "arguments": arguments, "preview": result.get("preview", {})}
        return ToolCallRecord(name, arguments, result, duration), pending

    async def _completion(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "temperature": self._temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        # One retry for a dropped connection. The client keeps connections open
        # between chats; after a quiet spell the server has often closed one,
        # and the first request on it fails with "Server disconnected without
        # sending a response". Retrying is safe: a completion only proposes
        # tool calls, and nothing runs until a response has arrived.
        for attempt in (1, 2):
            try:
                resp = await self._http().post(
                    f"{self._base_url}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self._api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                break
            except httpx.TimeoutException as exc:
                raise LLMError(f"DeepSeek timed out after {self._timeout_s:.0f}s") from exc
            except (httpx.RemoteProtocolError, httpx.ConnectError) as exc:
                if attempt == 2:
                    raise LLMError(f"could not reach DeepSeek: {exc}") from exc
                log.info("llm: connection to DeepSeek dropped (%s); retrying once", exc)
            except httpx.HTTPError as exc:
                raise LLMError(f"could not reach DeepSeek: {exc}") from exc

        if resp.status_code == 401:
            raise LLMError("DeepSeek rejected the API key (401). Check DEEPSEEK_API_KEY.")
        if resp.status_code == 402:
            raise LLMError("DeepSeek reports insufficient balance (402).")
        if resp.status_code == 429:
            raise LLMError("DeepSeek rate limit reached (429). Try again shortly.")
        if resp.status_code >= 400:
            raise LLMError(f"DeepSeek returned HTTP {resp.status_code}: {resp.text[:300]}")

        try:
            data = resp.json()
        except ValueError as exc:
            raise LLMError("DeepSeek returned a non-JSON response") from exc
        if not data.get("choices"):
            raise LLMError(f"DeepSeek response contained no choices: {str(data)[:300]}")
        return data


def _brief(result: dict[str, Any], limit: int = 160) -> str:
    text = json.dumps(result, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "…"
