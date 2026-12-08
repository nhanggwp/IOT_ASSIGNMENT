"use client";

/*
 * Microphone capture -> gateway STT -> straight to the assistant.
 *
 * The transcript is sent as soon as it arrives, so speaking is one step.
 * PhoWhisper mishears, so the misreading is handled downstream instead: the
 * system prompt tells the assistant to map near-misses ("bật quà") onto the
 * device command they resemble, say which command it understood, and ask back
 * rather than act when it cannot tell. Lasting changes such as automations
 * still wait for an explicit confirmation. The transcript gets no chat bubble
 * of its own while the page is open (it is still stored with the session, so
 * a reload shows it). The gateway deletes the uploaded audio as soon as it is
 * transcribed, so nothing is retained either side.
 */

import { useEffect, useRef, useState } from "react";

import { sttStatus, transcribe } from "@/lib/api";
import { Button, Spinner } from "./ui";

type Phase = "idle" | "recording" | "uploading";

export function VoiceButton({
  onTranscript,
  disabled,
}: {
  onTranscript: (text: string) => void;
  disabled?: boolean;
}) {
  const [phase, setPhase] = useState<Phase>("idle");
  const [note, setNote] = useState<string | null>(null);
  const [supported, setSupported] = useState(true);
  const [serviceReady, setServiceReady] = useState<boolean | null>(null);

  const recorder = useRef<MediaRecorder | null>(null);
  const chunks = useRef<Blob[]>([]);

  useEffect(() => {
    setSupported(
      typeof window !== "undefined" &&
        typeof window.MediaRecorder !== "undefined" &&
        Boolean(navigator.mediaDevices?.getUserMedia),
    );
    // Ask the gateway up front: PhoWhisper needs several GB of dependencies,
    // and telling the user before they record beats failing after.
    sttStatus()
      .then((s) => {
        setServiceReady(Boolean(s.available));
        if (!s.available && s.hint) setNote(String(s.hint));
      })
      .catch(() => setServiceReady(null));
  }, []);

  const stop = () => {
    recorder.current?.stop();
    recorder.current?.stream.getTracks().forEach((t) => t.stop());
    recorder.current = null;
  };

  useEffect(() => () => stop(), []);

  const start = async () => {
    setNote(null);
    let stream: MediaStream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch {
      setNote("Không truy cập được micro. Hãy cho phép quyền ghi âm trong trình duyệt.");
      return;
    }

    // WebM/Opus where available; Safari gives mp4, which the gateway also accepts.
    const mime = MediaRecorder.isTypeSupported("audio/webm")
      ? "audio/webm"
      : MediaRecorder.isTypeSupported("audio/mp4")
        ? "audio/mp4"
        : "";
    const rec = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
    chunks.current = [];

    rec.ondataavailable = (e) => e.data.size > 0 && chunks.current.push(e.data);
    rec.onstop = async () => {
      const type = rec.mimeType || "audio/webm";
      const blob = new Blob(chunks.current, { type });
      chunks.current = [];
      if (blob.size === 0) {
        setPhase("idle");
        setNote("Bản ghi rỗng — hãy thử giữ nút lâu hơn một chút.");
        return;
      }
      setPhase("uploading");
      try {
        const ext = type.includes("mp4") ? "mp4" : type.includes("ogg") ? "ogg" : "webm";
        const r = await transcribe(blob, `recording.${ext}`);
        if (r.text) {
          onTranscript(r.text);
          setNote(
            r.engine === "mock-echo"
              ? "STT đang ở chế độ mô phỏng: câu trả về là cố định, âm thanh không được phân tích."
              : null,
          );
        } else {
          setNote("Không nhận ra nội dung nào. Bạn thử nói rõ hơn hoặc gõ lệnh.");
        }
      } catch (e) {
        setNote(e instanceof Error ? e.message : String(e));
      } finally {
        setPhase("idle");
      }
    };

    rec.start();
    recorder.current = rec;
    setPhase("recording");
  };

  if (!supported) {
    return (
      <p className="text-xs text-ink/40">
        Trình duyệt này không hỗ trợ ghi âm — hãy gõ lệnh vào ô chat.
      </p>
    );
  }

  return (
    <div className="flex flex-col gap-1.5">
      <Button
        variant={phase === "recording" ? "danger" : "tertiary"}
        disabled={disabled || phase === "uploading" || serviceReady === false}
        onClick={() => (phase === "recording" ? stop() : start())}
        aria-pressed={phase === "recording"}
        title={
          serviceReady === false
            ? "Nhận dạng giọng nói chưa sẵn sàng trên gateway"
            : "Giữ để nói bằng tiếng Việt"
        }
      >
        {phase === "uploading" ? (
          <>
            <Spinner /> đang nhận dạng
          </>
        ) : phase === "recording" ? (
          <>
            <span className="h-2.5 w-2.5 animate-pulse rounded-full bg-white" /> Dừng ghi
          </>
        ) : (
          <>🎙 Nói</>
        )}
      </Button>
      {note ? <p className="max-w-xs text-xs leading-snug text-ink/50">{note}</p> : null}
    </div>
  );
}
