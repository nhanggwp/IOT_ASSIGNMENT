/*
 * The gateway's REST surface, one function per endpoint.
 *
 * The dashboard is exported as static files, so every call is made from the
 * browser to NEXT_PUBLIC_API_BASE. There is no Next.js server in production
 * and no server-side rendering of live data -- which also means no secrets
 * ever reach this bundle.
 */

import type {
  Automation,
  ChatResponse,
  CommandResponse,
  Device,
  EventRow,
  Health,
  SensorReadings,
  TelemetryPoint,
  Transcription,
} from "./types";

export const API_BASE =
  process.env.NEXT_PUBLIC_API_BASE?.replace(/\/$/, "") || "http://localhost:8000";

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${API_BASE}${path}`, {
      ...init,
      headers: {
        ...(init?.body && !(init.body instanceof FormData)
          ? { "Content-Type": "application/json" }
          : {}),
        ...init?.headers,
      },
    });
  } catch (cause) {
    // A network-level failure is the common case in this project (gateway not
    // running yet), so it gets a message that says what to do about it.
    throw new ApiError(0, `Không kết nối được gateway tại ${API_BASE}`);
  }

  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = typeof body?.detail === "string" ? body.detail : JSON.stringify(body?.detail ?? body);
    } catch {
      /* a non-JSON error body; the status text will have to do */
    }
    throw new ApiError(res.status, detail);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

const post = <T>(path: string, body?: unknown) =>
  request<T>(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });

// --------------------------------------------------------------- system ----
export const getHealth = () => request<Health>("/api/system/health");
export const getMode = () => request<Record<string, any>>("/api/system/mode");

// --------------------------------------------------------------- devices ---
export const listDevices = () =>
  request<{ devices: Device[]; count: number }>("/api/devices");

export const setLight = (body: {
  state: "on" | "off";
  color?: string | { r: number; g: number; b: number };
  brightness?: number;
  device_id?: string;
}) => post<CommandResponse>("/api/devices/light", body);

export const setFan = (body: { state: "on" | "off"; speed?: number; device_id?: string }) =>
  post<CommandResponse>("/api/devices/fan", body);

export const setLcd = (body: { line1?: string; line2?: string; device_id?: string }) =>
  post<CommandResponse>("/api/devices/lcd", body);

export const sendRawCommand = (body: {
  action: string;
  params?: Record<string, unknown>;
  device_id?: string;
  wait_for_ack?: boolean;
}) => post<CommandResponse>("/api/devices/command", body);

export const commandHistory = (limit = 30) =>
  request<{ commands: any[]; count: number }>(`/api/devices/history/commands?limit=${limit}`);

// ------------------------------------------------------------- telemetry ---
export const latestTelemetry = () =>
  request<{ source: string; ts: number; readings: SensorReadings }>("/api/telemetry/latest");

export const telemetryHistory = (hours = 6, limit = 500) =>
  request<{ points: TelemetryPoint[]; count: number }>(
    `/api/telemetry/history?hours=${hours}&limit=${limit}`,
  );

export const recentEvents = (limit = 60) =>
  request<{ events: EventRow[]; count: number }>(`/api/telemetry/events?limit=${limit}`);

export const telemetryStats = () => request<Record<string, any>>("/api/telemetry/stats");

// -------------------------------------------------------------------- ai ---
export const aiStatus = () => request<Record<string, any>>("/api/ai/status");

export const chat = (message: string, sessionId = "default") =>
  post<ChatResponse>("/api/ai/chat", { message, session_id: sessionId, use_history: true });

export const confirmTool = (tool: string, args: Record<string, unknown>, sessionId = "default") =>
  post<ChatResponse>("/api/ai/chat/confirm", {
    tool,
    arguments: args,
    session_id: sessionId,
  });

export const chatHistory = (sessionId = "default") =>
  request<{ messages: any[] }>(`/api/ai/history?session_id=${encodeURIComponent(sessionId)}`);

export const clearChat = (sessionId = "default") =>
  request<unknown>(`/api/ai/history?session_id=${encodeURIComponent(sessionId)}`, {
    method: "DELETE",
  });

// ------------------------------------------------------------------- stt ---
export const sttStatus = () => request<Record<string, any>>("/api/stt/status");

export const transcribe = (blob: Blob, filename = "recording.webm") => {
  const form = new FormData();
  form.append("file", blob, filename);
  return request<Transcription>("/api/stt/transcribe", { method: "POST", body: form });
};

// ----------------------------------------------------------- automations ---
export const listAutomations = () =>
  request<{ automations: Automation[]; count: number }>("/api/automations");

export const automationSchema = () => request<Record<string, any>>("/api/automations/schema");

export const validateAutomation = (condition: unknown, action: unknown) =>
  post<{ valid: boolean; error?: string; human?: string }>("/api/automations/validate", {
    condition,
    action,
  });

export const createAutomation = (body: {
  name?: string;
  description?: string;
  condition: unknown;
  action: unknown;
  enabled?: boolean;
}) => post<Automation>("/api/automations", body);

export const toggleAutomation = (id: string, enabled: boolean) =>
  request<Automation>(`/api/automations/${encodeURIComponent(id)}`, {
    method: "PATCH",
    body: JSON.stringify({ enabled }),
  });

export const deleteAutomation = (id: string) =>
  request<unknown>(`/api/automations/${encodeURIComponent(id)}`, { method: "DELETE" });

// --------------------------------------------------------------- coreiot ---
export const coreiotStatus = () => request<Record<string, any>>("/api/coreiot/status");
