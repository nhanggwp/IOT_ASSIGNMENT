/*
 * Mirrors of the gateway's REST/WebSocket payloads.
 *
 * These are hand-written from gateway/homepilot_gateway/schemas.py and
 * registry.py rather than generated, so they can drift. Where a field is
 * optional in the contract (`SensorReadings` allows a partially faulty node to
 * report only what it knows) it is optional here too -- the UI has to render a
 * reading that is missing, not assume a number.
 */

export type PowerState = "on" | "off";

export interface SensorReadings {
  temperature_c?: number | null;
  humidity_pct?: number | null;
  light_raw?: number | null;
  light_lux_est?: number | null;
  motion?: boolean | null;
}

export interface LightState {
  state: PowerState;
  color: { r: number; g: number; b: number };
  brightness: number;
  /** Added by the registry so the UI has a CSS colour without converting. */
  color_hex: string;
}

export interface FanState {
  state: PowerState;
  speed: number;
}

export interface Device {
  device_id: string;
  role: string;
  mode: "mock" | "real" | string;
  online: boolean;
  ip: string | null;
  firmware: string;
  rssi: number | null;
  uptime_s: number | null;
  last_seen_ts: number;
  last_telemetry_ts: number | null;
  last_state_ts: number | null;
  light: LightState;
  fan: FanState;
  readings: SensorReadings | null;
  last_command_id: string | null;
  last_ack_status: string | null;
  telemetry_count: number;
  command_count: number;
}

export interface CommandResponse {
  command_id: string;
  device_id: string;
  action: string;
  params: Record<string, unknown>;
  status: string;
  ok: boolean;
  /** False means the gateway sent it but no device confirmed. Shown as such. */
  acknowledged: boolean;
  error?: string | null;
  latency_ms?: number | null;
}

export interface TelemetryPoint {
  device_id: string;
  ts: number;
  temperature_c: number | null;
  humidity_pct: number | null;
  light_raw: number | null;
  light_lux_est: number | null;
  motion: number | null;
  mode: string;
}

export interface EventRow {
  id: number;
  ts: number;
  type: string;
  severity: "info" | "warning" | "critical";
  device_id: string | null;
  message: string;
  data_json?: string;
  data?: Record<string, unknown>;
}

export interface ChatResponse {
  text: string;
  tool_calls: Array<Record<string, unknown>>;
  pending_confirmation: Record<string, unknown> | null;
  rounds: number;
  truncated: boolean;
  usage: Record<string, unknown>;
}

export interface Transcription {
  text: string;
  language: string;
  duration_s: number | null;
  model: string;
  engine: string;
  confidence: number | null;
}

export interface Automation {
  id: string;
  name: string;
  description: string;
  enabled: boolean;
  condition: Record<string, unknown>;
  action: Record<string, unknown> | Array<Record<string, unknown>>;
  human?: string;
  fire_count: number;
  last_fired_at: number | null;
  source: string;
}

export interface Health {
  status: "ok" | "degraded";
  mock_mode: boolean;
  version: string;
  uptime_s: number;
  mqtt: Record<string, unknown>;
  devices: Record<string, unknown>;
  services: Record<string, unknown>;
}

/** Server -> client WebSocket frame. One JSON object per frame. */
export interface WsFrame {
  type:
    | "snapshot"
    | "telemetry"
    | "device_state"
    | "command_acked"
    | "anomaly"
    | "automation_fired"
    | "device_presence"
    | "ping"
    | string;
  ts: number;
  data: Record<string, any>;
}
