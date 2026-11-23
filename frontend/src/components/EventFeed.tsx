"use client";

/*
 * Anomalies, presence changes, automation firings and command outcomes, newest
 * first. Anomaly rows carry the detector's own reason string rather than a
 * generic label, because "độ ẩm 150%" tells the user what to check and
 * "bất thường" does not.
 */

import type { EventRow } from "@/lib/types";
import { Card, CardTitle, Chip } from "./ui";

const TYPE_LABEL: Record<string, string> = {
  anomaly: "Bất thường",
  device_presence: "Kết nối",
  automation_fired: "Tự động hoá",
  command_acked: "Lệnh",
  command_failed: "Lệnh lỗi",
  command_timeout: "Lệnh quá hạn",
  gateway_started: "Gateway",
  coreiot_rpc: "CoreIOT",
};

function tone(e: EventRow) {
  if (e.severity === "critical") return "alert" as const;
  if (e.severity === "warning") return "alert" as const;
  if (e.type === "anomaly") return "alert" as const;
  if (e.type === "automation_fired") return "select" as const;
  return "neutral" as const;
}

function when(ts: number) {
  const d = Date.now() - ts;
  if (d < 60_000) return "vừa xong";
  if (d < 3_600_000) return `${Math.floor(d / 60_000)} phút trước`;
  return new Date(ts).toLocaleTimeString("vi-VN", { hour: "2-digit", minute: "2-digit" });
}

export function EventFeed({ events }: { events: EventRow[] }) {
  const anomalies = events.filter((e) => e.type === "anomaly").length;

  return (
    <Card className="flex h-full flex-col">
      <CardTitle
        eyebrow="Theo dõi"
        title="Dòng sự kiện"
        aside={
          anomalies > 0 ? (
            <Chip tone="alert" dot>
              {anomalies} bất thường
            </Chip>
          ) : (
            <Chip tone="live" dot>
              bình thường
            </Chip>
          )
        }
      />

      {events.length === 0 ? (
        <p className="py-8 text-center text-sm text-ink/40">
          Chưa có sự kiện nào. Mọi thay đổi trạng thái sẽ hiện ở đây ngay khi xảy ra.
        </p>
      ) : (
        <ul className="-mx-1 max-h-[420px] space-y-2 overflow-y-auto px-1">
          {events.map((e) => (
            <li
              key={e.id}
              className={`rounded-field px-3 py-2.5 ${
                tone(e) === "alert" ? "bg-pink/8" : "bg-ink/4"
              }`}
            >
              <div className="flex items-center justify-between gap-3">
                <Chip tone={tone(e)} dot={tone(e) === "alert"}>
                  {TYPE_LABEL[e.type] ?? e.type}
                </Chip>
                <span className="shrink-0 text-xs text-ink/35">{when(e.ts)}</span>
              </div>
              <p className="mt-1.5 text-sm leading-snug text-ink/80">{e.message}</p>
              {e.device_id ? (
                <p className="mt-0.5 font-mono text-[0.6875rem] text-ink/35">{e.device_id}</p>
              ) : null}
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}
