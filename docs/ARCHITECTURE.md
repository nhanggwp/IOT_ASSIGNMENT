# Architecture

## The one idea

Everything in this system follows from a single constraint:

> **The gateway's view of a device changes only when a message from that device
> arrives over MQTT.**

No REST handler, no LLM tool, no automation rule and no CoreIOT RPC ever writes
a device's state directly. They all publish a command and then *wait to be
told* what happened. If nothing answers, the API returns `202` with
`acknowledged: false` and the dashboard says "đã gửi, chưa được xác nhận".

That constraint is what makes the system honest about hardware — and it is
also what makes `MOCK_MODE` meaningful. Swapping a Python simulator for an
ESP32 changes the device, not a single line of backend logic, because the
backend never had privileged knowledge of the device to begin with.

---

## Components

```
┌──────────────┐        ┌───────────────┐
│ ESP32 sensor │        │ ESP32         │     MOCK_MODE=false
│ node         │        │ controller    │
└──────┬───────┘        └───────┬───────┘
       │   ESP-NOW (sensor frames -> local rules R1-R4, state replies <-)
       └────────────┬───────────┘
                    │
              Wi-Fi │ MQTT (QoS 1)
                    │
         ┌──────────┴───────────┐
         │   MQTT broker        │   mosquitto (or scripts/dev_broker.py)
         └──────────┬───────────┘
                    │                          MOCK_MODE=true
                    │                ┌──────────────────────┐
                    ├────────────────┤ Virtual ESP32        │
                    │                │ (homepilot_sim)      │
                    │                └──────────────────────┘
         ┌──────────┴────────────────────────────────┐
         │  Gateway  (FastAPI, Python 3.11+)         │
         │                                           │
         │  mqtt/client   paho, threaded loop        │
         │       │        bridged to asyncio         │
         │       ▼                                   │
         │  registry      live device view           │
         │  telemetry     ingest + persistence       │
         │  db            SQLite (WAL)               │
         │  bus           async EventBus             │
         │  commands      send + ack correlation     │
         │  automation    condition DSL engine       │
         │  anomaly       Isolation Forest + rules   │
         │  llm           DeepSeek tool loop         │
         │  stt           PhoWhisper (lazy)          │
         │  coreiot       ThingsBoard bridge         │
         └──────────┬───────────────────┬────────────┘
                    │ REST              │ WebSocket /ws
         ┌──────────┴───────────────────┴────────────┐
         │  Dashboard (Next.js static export)        │
         └───────────────────────────────────────────┘
```

Roughly 15,000 lines across `contracts`, `gateway`, `ai`, `simulator`,
`firmware`, `frontend` and `tests`.

---

## Why each boundary is where it is

### `contracts/` is its own package

The message models are imported by the gateway, the simulator *and* the test
suite, and mirrored by hand into C++ headers. Putting them in the gateway
would make the simulator depend on the thing it is pretending to talk to.
Keeping them separate also means the firmware authors have one file to read.

`extra="forbid"` throughout: an unknown field is a loud error during
development rather than a silent mismatch in the field.

### MQTT is bridged into asyncio, not wrapped

`paho-mqtt` runs its own network thread. Rather than fight that, the client
keeps the threaded loop and hands every inbound message across with
`loop.call_soon_threadsafe`. Handlers then run as ordinary coroutines on the
gateway's event loop.

The subtlety this introduced — and a bug that took real debugging — is that
those handler tasks are fire-and-forget. On shutdown, a handler still in
flight would reach a database that lifespan had already closed, producing
`sqlite3.ProgrammingError: Cannot operate on a closed database` on *every*
run. The client now tracks in-flight tasks in a set and `stop()` drains them
before returning.

### One SQLite connection behind a lock

WAL mode, one `aiosqlite` connection, one `asyncio.Lock`. A connection pool
would be the usual answer, but the write volume here is one row per telemetry
sample per device — a few per second at most — and a single serialised
connection removes a whole class of concurrency bug for no measurable cost.

### An in-process event bus with bounded queues

`bus.py` fans events out to WebSocket clients. Each subscriber gets its own
bounded queue that **drops the oldest** event when full. A dashboard on a slow
connection therefore degrades to "misses some updates" rather than growing the
gateway's memory without limit, which is what an unbounded queue would do.

The WebSocket send loop races the queue against the client's disconnect
reader. Awaiting the queue alone meant a closed browser tab held its
subscriber for up to a full ping interval (25 s), because a disconnect is only
noticed when the next send fails.

### Commands are correlated, not assumed

`commands.py` publishes with a fresh `command_id`, registers a future, and
waits for a matching ack up to `COMMAND_TIMEOUT_S`. The three outcomes —
acked, timed out, rejected — are all represented and all reach the caller.
Nothing collapses a timeout into success.

---

## Request paths

### A command from the dashboard

```
POST /api/devices/light
  → validate (Pydantic)
  → commands.send(): build CommandMessage, publish QoS 1, await ack
  → device applies it, publishes ack then state
  → registry updates from the *state* message
  → EventBus → WebSocket → dashboard tile moves
  → audit row written to `commands` (issued_by=user, latency_ms)
```

If the ack never arrives, the response is still `202` with
`acknowledged: false`, the audit row records the timeout, and the UI shows it.

### A Vietnamese voice command

```
browser MediaRecorder → POST /api/stt/transcribe
  → written to a temp file, transcribed by PhoWhisper, file deleted
  → transcript returned to the browser (no chat bubble of its own)
  → the dashboard sends it to the assistant straight away
POST /api/ai/chat
  → DeepSeek tool-calling loop (bounded rounds)
  → tool `set_light` → the same commands.send() path as above
  → tool result (including acknowledged: false, if so) fed back to the model
  → model's reply + every tool call shown in the UI
```

The transcript is deliberately **not** auto-sent. PhoWhisper mishears, and a
misheard sentence that actuates hardware without review is the failure mode
worth designing out.

Two further guards in the LLM path:

* **A bounded round budget.** When it is exhausted the model is asked for a
  plain-language wrap-up *with no tools attached*, so it cannot keep acting.
* **A confirmation gate.** Tools that persist state (`create_automation`,
  `delete_automation`) return a `pending_confirmation` instead of executing.
  Only an explicit `POST /api/ai/chat/confirm` runs them. The model cannot
  talk its way past this; the gate is in the gateway, not the prompt.

### Anomaly detection

Isolation Forest over rolling-window features, with a deterministic
plausibility rule guard in front of it. The rules catch what a learned model
is bad at — humidity above 100 %, a temperature outside the sensor's physical
range, a value that has not changed for N samples — and the forest catches the
rest. Both paths publish to `homepilot/gateway/anomaly` and the event log.

Run-length features exist specifically for stuck sensors: a frozen reading is
perfectly "normal" to a point-wise model, which is why flatline recall started
at zero before the window features were added.

---

## Failure behaviour

| Failure | Behaviour |
|---|---|
| Broker down | Gateway retries with backoff; REST still serves history from SQLite; `/api/system/health` reports `mqtt.connected: false`. |
| Device loses power | Broker publishes its retained Last Will (`online: false`); dashboard marks it offline within the keepalive window. |
| Gateway restarts | Retained `state` / `status` replay on CONNACK, so the registry is repopulated without waiting for the next telemetry period. |
| DeepSeek unreachable | `/api/ai/chat` returns 502/503 with the provider's reason; the rest of the dashboard is unaffected. |
| PhoWhisper not installed | `/api/stt/status` reports `available: false` with a hint; the UI disables the mic and keeps the text box. |
| Command unacknowledged | `202`, `acknowledged: false`, visible in the UI and the audit log. |
| Dashboard on a slow link | Its event queue drops oldest; other clients unaffected. |

The gateway starts and serves the dashboard whether or not the LLM key, the
STT model or CoreIOT are configured. Optional subsystems report their own
status rather than preventing startup.

---

## Configuration

All through environment variables (`pydantic-settings`), `.env` for local use.
No credential is ever hardcoded, and `.env` is gitignored.

| Variable | Default | Effect |
|---|---|---|
| `MOCK_MODE` | `true` | Documentation + reporting; the backend path is identical either way |
| `MQTT_HOST` / `MQTT_PORT` | `localhost` / `1883` | Broker |
| `DEEPSEEK_API_KEY` | — | Assistant; absent ⇒ `/api/ai/*` reports unconfigured |
| `DEEPSEEK_MODEL` | `deepseek-chat` | Model name, not hardcoded |
| `STT_ENABLED` | `true` | PhoWhisper loading |
| `ANOMALY_ENABLED` | `true` | Detector |
| `COREIOT_ENABLED` | `false` | ThingsBoard bridge |
| `CORS_ORIGINS` | `localhost:3000,127.0.0.1:3000` | Dashboard origins |
| `COMMAND_TIMEOUT_S` | `5` | How long to wait for an ack |

### Hardening before anything leaves a lab

The development posture is deliberately permissive and is **not** suitable for
a network anyone else can reach:

* The broker allows anonymous connections. Set `allow_anonymous false` and a
  password file; put the credentials in the firmware's `secrets.h` and in
  `MQTT_USERNAME` / `MQTT_PASSWORD`.
* There is no TLS on MQTT. Use port 8883 with a CA certificate.
* The gateway has no authentication. It assumes a trusted LAN.
* `CORS_ORIGINS` must be narrowed to the real dashboard origin.

---

## What is deliberately absent

* **No device-state writes outside MQTT.** Stated here because it is the rule
  most tempting to break when a test is awkward to write.
* **No optimistic UI.** Covered above; it is the same rule at the other end.
* **No second uvicorn worker.** The gateway holds one MQTT connection and one
  in-process registry; a second worker would mean two gateways fighting over
  one client id.
* **No ORM.** Five tables and hand-written SQL are easier to audit than a
  mapping layer.
* **No charting library.** Two series on one time axis is a short `path`
  calculation; the dependency would outweigh the code it replaced.
