"use client";

/*
 * The dashboard. One screen, because the whole system has one room's worth of
 * state and splitting it across routes would mean losing the live socket on
 * every navigation.
 */

import { Automations } from "@/components/Automations";
import { Chat } from "@/components/Chat";
import { DeviceControls } from "@/components/DeviceControls";
import { EventFeed } from "@/components/EventFeed";
import { SensorGrid } from "@/components/SensorGrid";
import { StatusBar } from "@/components/StatusBar";
import { TelemetryChart } from "@/components/TelemetryChart";
import { Chip } from "@/components/ui";
import { useLiveState } from "@/lib/useLiveState";

export default function Page() {
  const live = useLiveState();

  return (
    <main className="mx-auto max-w-[1400px] px-4 py-8 sm:px-6 sm:py-10 lg:px-8">
      <StatusBar
        connection={live.connection}
        mockMode={live.mockMode}
        mqttConnected={live.mqttConnected}
        deviceCount={live.devices.length}
        onlineCount={live.devices.filter((d) => d.online).length}
      />

      <SensorGrid readings={live.readings} ts={live.readingsTs} />

      {/* min-w-0 on both columns: a grid item's default `min-width: auto` means
          it refuses to shrink below its content, so the chart's SVG pushed the
          whole page 42px wider than a 375px phone viewport. */}
      <div className="mt-4 grid gap-4 lg:grid-cols-3">
        <div className="min-w-0 space-y-4 lg:col-span-2">
          <TelemetryChart tick={live.telemetryTick} />
          <DeviceControls device={live.controller} />
          <Automations tick={live.telemetryTick} />
        </div>

        <div className="min-w-0 space-y-4">
          <Chat />
          <EventFeed events={live.feed} />
        </div>
      </div>

      <footer className="mt-10 flex flex-wrap items-center gap-3 border-t border-ink/10 pt-6 text-xs text-ink/40">
        <span>
          Mọi trạng thái hiển thị đều đến từ tin nhắn MQTT do thiết bị gửi về — không có trạng thái
          nào được giả lập ở phía giao diện.
        </span>
        {live.devices.map((d) => (
          <Chip key={d.device_id} tone={d.online ? "live" : "neutral"} dot={d.online}>
            {d.device_id} · {d.role} · fw {d.firmware}
          </Chip>
        ))}
      </footer>
    </main>
  );
}
