"use client";

/*
 * Every node the gateway knows, with the firmware version it reports. The
 * version comes from the node's own status message, so an OTA update shows
 * up here as soon as the rebooted board announces itself.
 */

import type { Device } from "@/lib/types";
import { Card, CardTitle, Chip } from "./ui";

const ROLE_LABEL: Record<string, string> = {
  controller_node: "Nút điều khiển",
  sensor_node: "Nút cảm biến",
};

function version(fw: string) {
  return /^\d/.test(fw) ? `v${fw}` : fw;
}

function seen(ts: number) {
  if (!ts) return "chưa thấy";
  const d = Date.now() - ts;
  if (d < 60_000) return "vừa xong";
  if (d < 3_600_000) return `${Math.floor(d / 60_000)} phút trước`;
  return new Date(ts).toLocaleTimeString("vi-VN", { hour: "2-digit", minute: "2-digit" });
}

export function DeviceList({ devices }: { devices: Device[] }) {
  const online = devices.filter((d) => d.online).length;

  return (
    <Card>
      <CardTitle
        eyebrow="Mạng thiết bị"
        title="Nút ESP32"
        aside={
          <Chip tone={online === devices.length && online > 0 ? "live" : "alert"} dot>
            {online}/{devices.length} online
          </Chip>
        }
      />

      {devices.length === 0 ? (
        <p className="py-6 text-center text-sm text-ink/40">Gateway chưa nhận được thiết bị nào.</p>
      ) : (
        <ul className="space-y-2">
          {devices.map((d) => (
            <li key={d.device_id} className="rounded-field bg-ink/4 px-4 py-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="min-w-0">
                  <p className="text-sm font-semibold text-ink">{ROLE_LABEL[d.role] ?? d.role}</p>
                  <p className="font-mono text-[0.6875rem] text-ink/45">{d.device_id}</p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <Chip tone="select">Firmware {version(d.firmware)}</Chip>
                  <Chip tone={d.online ? "live" : "alert"} dot>
                    {d.online ? "online" : "offline"}
                  </Chip>
                </div>
              </div>
              <p className="mt-2 text-xs text-ink/45 nums">
                {d.ip ?? "—"}
                {d.rssi != null ? ` · ${d.rssi} dBm` : ""} · {seen(d.last_seen_ts)}
              </p>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}
