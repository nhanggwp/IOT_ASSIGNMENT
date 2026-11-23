"use client";

/*
 * The header, and the one place that answers "is what I'm looking at real?".
 *
 * MOCK vs REAL is stated plainly and prominently. A dashboard that looks
 * identical whether it is driving an ESP32 or a Python simulator would make
 * every screenshot of it worthless as evidence, so the mode badge is part of
 * the title block rather than hidden in a settings page.
 */

import { useEffect, useState } from "react";

import { API_BASE, coreiotStatus } from "@/lib/api";
import type { Connection } from "@/lib/useLiveState";
import { Chip } from "./ui";

export function StatusBar({
  connection,
  mockMode,
  mqttConnected,
  deviceCount,
  onlineCount,
}: {
  connection: Connection;
  mockMode: boolean | null;
  mqttConnected: boolean | null;
  deviceCount: number;
  onlineCount: number;
}) {
  const [coreiot, setCoreiot] = useState<{ enabled: boolean; verified: boolean } | null>(null);

  useEffect(() => {
    coreiotStatus()
      .then((s) =>
        setCoreiot({
          enabled: Boolean(s.enabled),
          verified: Boolean(s.verified_against_live_platform),
        }),
      )
      .catch(() => setCoreiot(null));
  }, []);

  return (
    <header className="mb-8">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <p className="eyebrow mb-1.5">Bảng điều khiển nhà thông minh</p>
          <h1 className="font-display text-[2.5rem] leading-none font-semibold tracking-tight text-ink sm:text-[3rem]">
            HomePilot
          </h1>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {mockMode === null ? null : mockMode ? (
            <Chip tone="select" dot>
              MOCK — thiết bị mô phỏng
            </Chip>
          ) : (
            <Chip tone="live" dot>
              REAL — ESP32 thật
            </Chip>
          )}

          <Chip tone={connection === "open" ? "live" : "alert"} dot>
            {connection === "open"
              ? "WebSocket trực tiếp"
              : connection === "connecting"
                ? "đang kết nối…"
                : "mất kết nối"}
          </Chip>

          <Chip tone={mqttConnected ? "live" : mqttConnected === false ? "alert" : "neutral"} dot>
            MQTT {mqttConnected ? "đã nối" : mqttConnected === false ? "chưa nối" : "—"}
          </Chip>

          <Chip tone={onlineCount > 0 ? "live" : "neutral"}>
            {onlineCount}/{deviceCount} thiết bị online
          </Chip>

          {coreiot?.enabled ? (
            <Chip tone={coreiot.verified ? "live" : "alert"}>
              CoreIOT {coreiot.verified ? "đã kiểm chứng" : "chưa kiểm chứng trên nền tảng thật"}
            </Chip>
          ) : null}
        </div>
      </div>

      {connection === "closed" ? (
        <p className="mt-4 rounded-field bg-pink/8 px-4 py-3 text-sm text-ink/70">
          Không kết nối được gateway tại <code className="font-mono">{API_BASE}</code>. Hãy chạy{" "}
          <code className="font-mono">uvicorn homepilot_gateway.main:app</code> hoặc{" "}
          <code className="font-mono">docker compose up</code>, rồi thử lại — trang sẽ tự kết nối
          lại.
        </p>
      ) : null}
    </header>
  );
}
