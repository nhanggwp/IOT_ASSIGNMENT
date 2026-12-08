"use client";

/*
 * The Vietnamese assistant.
 *
 * Two things here are not cosmetic:
 *
 * 1. Every tool the model ran is shown, with the device's own answer. If a
 *    command was sent but not acknowledged, the row says so -- the assistant's
 *    prose is never the only evidence that something happened.
 * 2. Tools that persist state (creating or deleting an automation) come back
 *    as `pending_confirmation` and are executed only after the user presses
 *    confirm here. The model cannot talk its way past that gate.
 */

import { useEffect, useRef, useState } from "react";

import { aiStatus, chat, chatHistory, clearChat, confirmTool } from "@/lib/api";
import type { ChatResponse } from "@/lib/types";
import { Button, Card, CardTitle, Chip, Spinner } from "./ui";
import { VoiceButton } from "./VoiceButton";

interface Turn {
  role: "user" | "assistant";
  text: string;
  toolCalls?: Array<Record<string, any>>;
  truncated?: boolean;
}

const SUGGESTIONS = [
  "Bật đèn màu xanh",
  "Phòng có nóng không?",
  "Tắt hết thiết bị đi",
  "Nếu trên 30 độ thì bật quạt",
];

/** One executed tool, rendered from the result the gateway actually returned. */
function ToolRow({ call }: { call: Record<string, any> }) {
  const r = (call.result ?? {}) as Record<string, any>;
  const acked = r.acknowledged;
  const tone = acked === true ? "live" : acked === false ? "alert" : "select";
  const label =
    acked === true
      ? "thiết bị đã xác nhận"
      : acked === false
        ? `chưa được xác nhận${r.status ? ` · ${r.status}` : ""}`
        : r.ok === false
          ? "thất bại"
          : "đã thực hiện";

  return (
    <div className="rounded-field bg-ink/4 px-3 py-2">
      <div className="flex flex-wrap items-center gap-2">
        <code className="font-mono text-xs text-purple">{call.name}</code>
        <Chip tone={tone as any} dot={acked === true}>
          {label}
        </Chip>
        {typeof call.duration_ms === "number" ? (
          <span className="text-xs text-ink/35 nums">{call.duration_ms} ms</span>
        ) : null}
      </div>
      {call.arguments && Object.keys(call.arguments).length > 0 ? (
        <p className="mt-1 font-mono text-[0.6875rem] leading-snug break-all text-ink/45">
          {JSON.stringify(call.arguments)}
        </p>
      ) : null}
      {/* The agent's own caveat, e.g. "CHƯA được thiết bị xác nhận". */}
      {r.advice ? <p className="mt-1 text-xs text-ink/60">{String(r.advice)}</p> : null}
      {r.error ? <p className="mt-1 text-xs text-pink">{String(r.error)}</p> : null}
    </div>
  );
}

export function Chat() {
  const [turns, setTurns] = useState<Turn[]>([]);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [configured, setConfigured] = useState<boolean | null>(null);
  const [hint, setHint] = useState<string | null>(null);
  const [pending, setPending] = useState<ChatResponse["pending_confirmation"]>(null);

  const scroller = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    aiStatus()
      .then((s) => {
        setConfigured(Boolean(s.configured));
        if (!s.configured) setHint(s.hint ? String(s.hint) : null);
      })
      .catch(() => setConfigured(null));

    chatHistory()
      .then((r) => {
        const rows = (r.messages ?? []) as Array<Record<string, any>>;
        setTurns(
          rows
            .filter((m) => m.role === "user" || m.role === "assistant")
            .map((m) => ({
              role: m.role as Turn["role"],
              text: String(m.content ?? ""),
              toolCalls: safeJson(m.tools_json),
            }))
            .filter((t) => t.text || (t.toolCalls && t.toolCalls.length > 0)),
        );
      })
      .catch(() => {
        /* no history is a normal first run */
      });
  }, []);

  useEffect(() => {
    scroller.current?.scrollTo({ top: scroller.current.scrollHeight, behavior: "smooth" });
  }, [turns, busy, pending]);

  // A voice command is sent without a bubble of its own: only the
  // assistant's reply shows, and that reply says which command it understood.
  const send = async (text: string, { showTurn = true }: { showTurn?: boolean } = {}) => {
    const message = text.trim();
    if (!message || busy) return;
    if (showTurn) setDraft("");
    setError(null);
    setPending(null);
    if (showTurn) setTurns((t) => [...t, { role: "user", text: message }]);
    setBusy(true);
    try {
      const r = await chat(message);
      setTurns((t) => [
        ...t,
        { role: "assistant", text: r.text, toolCalls: r.tool_calls, truncated: r.truncated },
      ]);
      if (r.pending_confirmation) setPending(r.pending_confirmation);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
      input.current?.focus();
    }
  };

  const approve = async () => {
    if (!pending) return;
    const tool = String(pending.tool);
    const args = (pending.arguments ?? {}) as Record<string, unknown>;
    setBusy(true);
    setPending(null);
    try {
      const r = await confirmTool(tool, args);
      setTurns((t) => [
        ...t,
        {
          role: "assistant",
          text: `Đã xác nhận và thực hiện: ${tool}`,
          toolCalls: [{ name: tool, arguments: args, result: (r as any).result ?? r }],
        },
      ]);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const reset = async () => {
    try {
      await clearChat();
    } catch {
      /* clearing is best-effort; the local view resets regardless */
    }
    setTurns([]);
    setPending(null);
    setError(null);
  };

  return (
    <Card className="flex min-h-[520px] flex-col">
      <CardTitle
        eyebrow="Trợ lý"
        title="Ra lệnh bằng tiếng Việt"
        aside={
          <div className="flex items-center gap-2">
            {configured === false ? (
              <Chip tone="alert">chưa cấu hình</Chip>
            ) : configured ? (
              <Chip tone="live" dot>
                DeepSeek
              </Chip>
            ) : null}
            {turns.length > 0 ? (
              <Button variant="ghost" size="sm" onClick={reset}>
                Xoá
              </Button>
            ) : null}
          </div>
        }
      />

      {configured === false ? (
        <p className="mb-4 rounded-field bg-pink/8 px-4 py-3 text-sm text-ink/70">
          Trợ lý chưa sẵn sàng. {hint ?? "Đặt DEEPSEEK_API_KEY trong tệp .env của gateway."}
        </p>
      ) : null}

      <div ref={scroller} className="-mx-1 flex-1 space-y-4 overflow-y-auto px-1">
        {turns.length === 0 && !busy ? (
          <div className="flex h-full flex-col items-start justify-center gap-3 py-6">
            <p className="text-sm text-ink/45">
              Thử một câu lệnh — trợ lý sẽ gọi đúng thiết bị qua MQTT và báo lại kết quả thật.
            </p>
            <div className="flex flex-wrap gap-2">
              {SUGGESTIONS.map((s) => (
                <button
                  key={s}
                  onClick={() => send(s)}
                  className="h-10 rounded-pill border border-purple/30 px-4 text-sm text-purple transition-colors hover:bg-purple/8"
                >
                  {s}
                </button>
              ))}
            </div>
          </div>
        ) : null}

        {turns.map((t, i) => (
          <div key={i} className={t.role === "user" ? "flex justify-end" : ""}>
            <div className={t.role === "user" ? "max-w-[85%]" : "w-full"}>
              <div
                className={
                  t.role === "user"
                    ? "rounded-[20px] rounded-br-md bg-ink px-4 py-2.5 text-[0.9375rem] text-white"
                    : "rounded-[20px] rounded-bl-md bg-white/70 px-4 py-2.5 text-[0.9375rem] leading-relaxed text-ink"
                }
              >
                {t.text || <span className="text-ink/40">(không có nội dung)</span>}
              </div>

              {t.toolCalls && t.toolCalls.length > 0 ? (
                <div className="mt-2 space-y-1.5">
                  {t.toolCalls.map((c, j) => (
                    <ToolRow key={j} call={c} />
                  ))}
                </div>
              ) : null}

              {t.truncated ? (
                <p className="mt-1.5 text-xs text-ink/45">
                  Trợ lý đã dùng hết số lượt gọi tool cho phép trong một câu.
                </p>
              ) : null}
            </div>
          </div>
        ))}

        {busy ? (
          <p className="flex items-center gap-2 text-sm text-ink/40">
            <Spinner /> đang suy nghĩ…
          </p>
        ) : null}

        {pending ? (
          <div className="rounded-field border-2 border-purple/35 bg-purple/6 p-4">
            <p className="eyebrow mb-1">Cần bạn xác nhận</p>
            <p className="text-sm text-ink/80">
              Trợ lý muốn chạy <code className="font-mono text-purple">{String(pending.tool)}</code>.
              Thao tác này lưu thay đổi lâu dài nên sẽ chỉ chạy khi bạn đồng ý.
            </p>
            {pending.preview && Object.keys(pending.preview as object).length > 0 ? (
              <pre className="mt-2 overflow-x-auto rounded-field bg-white/60 p-3 font-mono text-[0.6875rem] leading-snug">
                {JSON.stringify(pending.preview, null, 2)}
              </pre>
            ) : null}
            <div className="mt-3 flex gap-2">
              <Button size="sm" onClick={approve}>
                Đồng ý
              </Button>
              <Button variant="ghost" size="sm" onClick={() => setPending(null)}>
                Bỏ qua
              </Button>
            </div>
          </div>
        ) : null}

        {error ? <p className="text-sm text-pink">{error}</p> : null}
      </div>

      <div className="mt-4 flex items-end gap-2 border-t border-ink/10 pt-4">
        <textarea
          ref={input}
          rows={1}
          value={draft}
          placeholder="Bật đèn màu xanh…"
          disabled={busy || configured === false}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              send(draft);
            }
          }}
          className="max-h-32 min-h-[52px] flex-1 resize-y rounded-field border border-ink/12 bg-white/60 px-4 py-3.5 text-[0.9375rem] placeholder:text-ink/30 disabled:opacity-50"
        />
        <VoiceButton onTranscript={(t) => send(t, { showTurn: false })} disabled={busy} />
        <Button onClick={() => send(draft)} disabled={busy || !draft.trim()}>
          Gửi
        </Button>
      </div>
    </Card>
  );
}

function safeJson(raw: unknown): Array<Record<string, any>> | undefined {
  if (typeof raw !== "string" || !raw) return undefined;
  try {
    const v = JSON.parse(raw);
    return Array.isArray(v) && v.length > 0 ? v : undefined;
  } catch {
    return undefined;
  }
}
