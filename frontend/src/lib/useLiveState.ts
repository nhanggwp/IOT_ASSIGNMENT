"use client";

/*
 * The dashboard's single source of live truth.
 *
 * Everything shown about a device comes from the gateway, which in turn only
 * ever reflects what arrived on MQTT. This hook therefore does NOT optimistically
 * apply a command: pressing "on" sends a request, and the tile changes when
 * (and only when) the device's new state comes back over the socket. That is
 * deliberate -- an optimistic toggle would show a light as on while the bulb
 * sat dark, which is the one thing this UI must never do.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { API_BASE, listDevices, recentEvents } from "./api";
import type { Device, EventRow, SensorReadings, WsFrame } from "./types";

const WS_URL = `${API_BASE.replace(/^http/, "ws")}/ws`;

/** Reconnect delay: fast at first, then backing off, so a restarted gateway is
 *  picked up immediately but an absent one is not hammered. */
const BACKOFF_MS = [500, 1000, 2000, 4000, 8000, 15000];
const MAX_FEED = 60;

export type Connection = "connecting" | "open" | "closed";

export interface LiveState {
  connection: Connection;
  mockMode: boolean | null;
  mqttConnected: boolean | null;
  devices: Device[];
  /** The controller the single-device UI acts on; null until one is heard from. */
  controller: Device | null;
  readings: SensorReadings | null;
  readingsTs: number | null;
  feed: EventRow[];
  /** Bumped on every telemetry frame, so charts can refetch without polling. */
  telemetryTick: number;
  lastError: string | null;
  refresh: () => void;
}

export function useLiveState(): LiveState {
  const [connection, setConnection] = useState<Connection>("connecting");
  const [mockMode, setMockMode] = useState<boolean | null>(null);
  const [mqttConnected, setMqttConnected] = useState<boolean | null>(null);
  const [devices, setDevices] = useState<Device[]>([]);
  const [readings, setReadings] = useState<SensorReadings | null>(null);
  const [readingsTs, setReadingsTs] = useState<number | null>(null);
  const [feed, setFeed] = useState<EventRow[]>([]);
  const [telemetryTick, setTelemetryTick] = useState(0);
  const [lastError, setLastError] = useState<string | null>(null);

  const socket = useRef<WebSocket | null>(null);
  const attempt = useRef(0);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const alive = useRef(true);
  const synthetic = useRef(-1); // negative ids for socket-born feed entries

  const upsertDevice = useCallback((incoming: Device) => {
    setDevices((prev) => {
      const i = prev.findIndex((d) => d.device_id === incoming.device_id);
      if (i === -1) return [...prev, incoming];
      const next = [...prev];
      next[i] = { ...next[i], ...incoming };
      return next;
    });
  }, []);

  const pushFeed = useCallback((row: Omit<EventRow, "id">) => {
    setFeed((prev) => [{ id: synthetic.current--, ...row }, ...prev].slice(0, MAX_FEED));
  }, []);

  /** REST catch-up: used on mount and whenever the socket reopens, because a
   *  snapshot covers devices but not the historical event log. */
  const refresh = useCallback(() => {
    listDevices()
      .then((r) => setDevices(r.devices))
      .catch((e) => setLastError(e.message));
    recentEvents(MAX_FEED)
      .then((r) => setFeed(r.events))
      .catch(() => {
        /* the feed is non-essential; the socket will fill it as events happen */
      });
  }, []);

  useEffect(() => {
    alive.current = true;

    const handle = (frame: WsFrame) => {
      switch (frame.type) {
        case "snapshot":
          if (Array.isArray(frame.data.devices)) setDevices(frame.data.devices);
          setMockMode(frame.data.mock_mode ?? null);
          setMqttConnected(frame.data.mqtt_connected ?? null);
          break;

        case "telemetry": {
          const r = (frame.data.readings ?? frame.data) as SensorReadings;
          setReadings(r);
          setReadingsTs(frame.ts);
          setTelemetryTick((n) => n + 1);
          if (frame.data.device_id) {
            setDevices((prev) =>
              prev.map((d) =>
                d.device_id === frame.data.device_id
                  ? { ...d, readings: r, last_telemetry_ts: frame.ts, online: true }
                  : d,
              ),
            );
          }
          break;
        }

        case "device_state":
          // The nesting differs between frames; accept either shape.
          if (frame.data.device) upsertDevice(frame.data.device as Device);
          else if (frame.data.device_id) upsertDevice(frame.data as Device);
          break;

        case "command_acked":
          pushFeed({
            ts: frame.ts,
            type: "command_acked",
            severity: frame.data.status === "ok" ? "info" : "warning",
            device_id: frame.data.device_id ?? null,
            message:
              frame.data.status === "ok"
                ? `Thiết bị đã xác nhận ${frame.data.action ?? "lệnh"}`
                : `Lệnh ${frame.data.action ?? ""} trả về ${frame.data.status}`,
            data: frame.data,
          });
          break;

        case "anomaly":
          pushFeed({
            ts: frame.ts,
            type: "anomaly",
            severity: (frame.data.severity as EventRow["severity"]) ?? "warning",
            device_id: frame.data.device_id ?? null,
            message: frame.data.reason ?? frame.data.message ?? "Phát hiện bất thường",
            data: frame.data,
          });
          break;

        case "automation_fired":
          pushFeed({
            ts: frame.ts,
            type: "automation_fired",
            severity: "info",
            device_id: frame.data.device_id ?? null,
            message: frame.data.name
              ? `Tự động hoá "${frame.data.name}" đã chạy`
              : "Một tự động hoá đã chạy",
            data: frame.data,
          });
          break;

        case "device_presence":
          setMqttConnected(true);
          pushFeed({
            ts: frame.ts,
            type: "device_presence",
            severity: frame.data.online ? "info" : "warning",
            device_id: frame.data.device_id ?? null,
            message: `${frame.data.device_id ?? "Thiết bị"} ${
              frame.data.online ? "đã kết nối" : "mất kết nối"
            }`,
            data: frame.data,
          });
          if (frame.data.device_id) {
            setDevices((prev) =>
              prev.map((d) =>
                d.device_id === frame.data.device_id
                  ? { ...d, online: Boolean(frame.data.online) }
                  : d,
              ),
            );
          }
          break;

        case "ping":
        default:
          break;
      }
    };

    const connect = () => {
      if (!alive.current) return;
      setConnection(attempt.current === 0 ? "connecting" : "connecting");

      let ws: WebSocket;
      try {
        ws = new WebSocket(WS_URL);
      } catch {
        schedule();
        return;
      }
      socket.current = ws;

      ws.onopen = () => {
        if (!alive.current) return;
        attempt.current = 0;
        setConnection("open");
        setLastError(null);
        refresh();
      };

      ws.onmessage = (ev) => {
        if (!alive.current) return;
        try {
          handle(JSON.parse(ev.data as string) as WsFrame);
        } catch {
          /* a frame we cannot parse is dropped rather than breaking the feed */
        }
      };

      ws.onerror = () => {
        if (alive.current) setLastError(`Mất kết nối tới ${WS_URL}`);
      };

      ws.onclose = () => {
        if (!alive.current) return;
        setConnection("closed");
        schedule();
      };
    };

    const schedule = () => {
      const delay = BACKOFF_MS[Math.min(attempt.current, BACKOFF_MS.length - 1)];
      attempt.current += 1;
      timer.current = setTimeout(connect, delay);
    };

    refresh();
    connect();

    return () => {
      alive.current = false;
      if (timer.current) clearTimeout(timer.current);
      // Clear onclose first: otherwise unmounting schedules a reconnect.
      if (socket.current) {
        socket.current.onclose = null;
        socket.current.close();
      }
    };
  }, [pushFeed, refresh, upsertDevice]);

  const controller = useMemo(() => {
    if (devices.length === 0) return null;
    return (
      devices.find((d) => d.role === "controller_node" && d.online) ??
      devices.find((d) => d.role === "controller_node") ??
      devices.find((d) => d.online) ??
      devices[0]
    );
  }, [devices]);

  // Readings may arrive before any device frame; fall back to the registry copy.
  const effectiveReadings = readings ?? controller?.readings ?? null;

  return {
    connection,
    mockMode,
    mqttConnected,
    devices,
    controller,
    readings: effectiveReadings,
    readingsTs,
    feed,
    telemetryTick,
    lastError,
    refresh,
  };
}
