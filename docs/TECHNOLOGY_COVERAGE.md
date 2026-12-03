# Technology coverage

How each required technology is implemented, and — separately — **how far it
has actually been verified**. The two are not the same, and conflating them is
the thing this document exists to prevent.

## Verification tiers

| Tier | Meaning |
|---|---|
| **T1 — Verified on real hardware** | Run on physical devices and observed to work. |
| **T2 — Verified in software** | Exercised by automated tests against a real broker / real API, with no hardware. |
| **T3 — Compiles / implemented, unverified** | The code exists and builds, but has never run against the thing it targets. |
| **T4 — Not implemented** | Absent. |

> **The sensor path is T1 as of 2026-11-24**: an OhStem Yolo UNO with DHT20,
> LDR and PIR has been flashed and observed publishing real readings that the
> gateway ingests and forwards to CoreIOT.
>
> **The command path is T1 as far as the controller, and no further.** A second
> board (Yolo:Bit S3) runs the controller firmware, and commands from the web
> UI, from a CoreIOT dashboard switch and from a CoreIOT rule chain all arrive
> and come back acknowledged with the board's own boot-relative timestamp. But
> an acknowledgement is the firmware saying it set the pin. **No actuator has
> been observed physically responding** -- the fan does not spin -- so the LED,
> fan and LCD themselves stay T3, and say so.

---

## Required technologies

### T06 — MQTT

**Tier: T1.** Promoted from T2 on 2026-11-24: two physical ESP32-S3 boards are
on the broker over Wi-Fi — a sensor node publishing telemetry continuously, and
a controller node receiving commands and answering with acks and retained
state. The subtle parts of the contract are still the software tests' business;
what hardware adds is that the firmware's own MQTT path now runs.

Full contract in `docs/MQTT_CONTRACT.md`. QoS 1 throughout, retained `state`
and `status`, Last-Will-and-Testament per device, wildcard subscriptions, and
`command_id` de-duplication on both sides.

Verified against a **real MQTT broker**, not a mock: the test suite starts an
in-process `amqtt` broker on a free port, so QoS 1 delivery, retained-message
replay on CONNACK, wildcard matching and LWT are all genuinely exercised. That
matters because nearly all the subtle behaviour in this system — ack
correlation, retained-state recovery, LWT-driven offline detection — exists
only at the broker boundary and a stubbed client would test none of it.

*Also verified, on hardware:* an ESP32 publishing over Wi-Fi, both ways. The
sensor node's readings arrive and are ingested; commands reach the controller
and come back acknowledged with the board's own boot-relative timestamp, so the
answer is a device's and not a replay.
*Not verified:* QoS-1 retry behaviour and LWT timing over a *flaky* Wi-Fi link
rather than a good one. Both are exercised against the in-process broker; the
failure modes a bad radio produces are not.

---

### T07 — Sensor nodes (DHT20, LDR, PIR)

**Tier: T1.** Promoted from T3 on 2026-11-24: an OhStem Yolo UNO (ESP32-S3) is
running this firmware with all three sensors attached, and all three produce
real readings. The pins below are the ones actually in use, not placeholders:
DHT20 on I²C SDA **GPIO11** / SCL **GPIO12**, LDR on **GPIO4**, PIR on
**GPIO6**.

`firmware/sensor_node/src/main.cpp` runs five FreeRTOS tasks pinned across
both cores: DHT20 (priority 3), light with a 5-sample median, PIR (priority 4,
ISR-driven with a 5 s hold), ESP-NOW, and MQTT (priority 2, core 0). Shared
readings sit behind a mutex.

The DHT20 driver (`firmware/shared/homepilot_dht20.h`) is written from the
datasheet — I²C at `0x38`, CRC-8 with polynomial `0x31` and init `0xFF`,
all-zero-frame rejection. **It never returns the last good value on failure**,
so a dead sensor looks dead rather than frozen, and the gateway's stuck-sensor
detection still works.

*Verified:* compiles for 8 board/peripheral combinations; the telemetry
contract and the gateway's ingest path are covered by tests.
*Verified on hardware:* DHT20 returning plausible, changing temperature and
humidity (32.07 °C / 69.94 % at the time of writing); the LDR tracking ambient
light (`light_raw` moving between roughly 240 and 400 as the room changed); and
the PIR firing **and releasing** — motion went true and then back to false, so
the 5 s hold and the ISR both work rather than the input being stuck high.
*Seen once, unexplained:* a single `ldr: fault` at `seq=78`, after which the
channel recovered. A loose Grove connector is the obvious suspect and it has
not recurred; the driver reporting a fault instead of repeating the last good
value is why it was visible at all.

---

### ESP-NOW link and local rules (course code T06)

**Tier: T3** — builds for every board environment, never run on two boards.

Two-way and broker-free. The sensor node sends a packed `SensorFrame` (magic,
version, type, seq, fixed-point readings with explicit "absent" values) every
2 s and immediately on a motion edge. The controller runs four rules on it —
motion + dark → light on, 60 s idle → that light off, > 30 °C → fan on,
< 28 °C → that fan off — and answers each frame with a `StateFrame` that
echoes the sensor's seq, so the sensor logs the round-trip time and delivery
ratio. Both sides learn each other's MAC from the first frame and switch from
broadcast to unicast.

Rules never fight the rest of the system: an MQTT command or a local `/light`
`/fan` call holds that actuator for 5 min, and a rule only switches off what a
rule switched on. Rule-driven changes are published as retained state, so the
dashboard and CoreIOT see them. Runtime switch: `GET /rules?enabled=0|1`.

*Replaces:* a one-way mirror that memcpy'd `SensorSample` (including
`const char*` pointers) and accepted any frame of the right size, plus a
single "light on while MQTT is down" fallback that never turned the light off.
*Not verified:* any of it on hardware — see `docs/HARDWARE_TESTING.md` §10a
for the checks and the numbers (RTT, delivery ratio) to record.

---

### T08 — Actuators (RGB LED, fan, LCD)

**Tier: T3 for the actuators themselves; T1 for the command path up to the
board.** A Yolo:Bit S3 runs this firmware and acknowledges commands, so the
path web UI / CoreIOT → gateway → MQTT → board is real. What has *not* been
observed is anything moving or lighting up. That distinction is the whole point
of this document, so: `ack_status: applied` is the firmware reporting that it
set the pin.

The firmware no longer takes its own pin map on trust. `/status` reports the
pins it actually compiled with, and the live board answers `fan_pwm: 1`,
`ws2812: 21`, `i2c_sda: 11`, `i2c_scl: 12` — so a wiring argument is settled by
asking the board instead of reading a build file. It also reports
`fan_pwm_attached: true`, meaning LEDC accepted that pin; that rules out a
silent PWM failure as the reason the fan does not spin, and leaves the motor
rail (the breakout is marked VIN +5–9 V) as the open question. All 25 probeable
GPIOs were pulsed in turn through `/pin` with none moving the fan.

`firmware/controller_node/src/main.cpp`: validate-before-move, then **ack
before state**, so the gateway can always attribute a state change to a
command. LEDC PWM through a shim (`homepilot_pwm.h`) that supports both the
channel API and arduino-esp32 core 3.x's pin-based API.

Honest degradation is built in: a `set_lcd` with no display attached is acked
**`error`**, not `applied`. With `HP_FAN_HAS_SPEED_CONTROL=0` (a relay driver)
any speed above 0 becomes full on and is *reported that way*.

Motor safety is enforced in documentation and in the code's structure: the fan
pin drives a **driver input**, never a motor. See `docs/HARDWARE_WIRING.md`.

*Verified:* the full command → ack → state → registry → dashboard path, end to
end, against a real broker.
*Verified on hardware:* that path with a real board at the far end, driven from
the web UI, from a CoreIOT dashboard switch and from a CoreIOT rule chain — 13
commands, `ack_status: applied`.
*Not verified:* that an LED lights or a fan spins.

---

### T09 — Gateway / backend

**Tier: T2.**

FastAPI with an app factory and `lifespan`, `paho-mqtt` 2.x bridged into
asyncio, SQLite in WAL mode behind a single connection and lock, an async
event bus with bounded per-subscriber queues, command correlation with
timeouts, and an audit log recording `issued_by` and latency for every command.

REST and WebSocket surfaces are covered by tests that run the real app through
`httpx.ASGITransport` and a real in-process uvicorn respectively.

---

### T10 — Web dashboard

**Tier: T2.**

Next.js 15/16 App Router, React 19, Tailwind v4, exported as static files and
served by Nginx. Applies the supplied design system exactly: mist/surface/ink
/cyan/purple/pink, Fraunces over DM Sans, 30 px cards, 48–52 px pill buttons.

The dashboard never shows state it was not told about: no optimistic updates,
absent readings render as "—" rather than 0, stale readings are labelled, and
MOCK/REAL is in the header so a screenshot says which world it came from.

*Verified:* build and typecheck clean; rendered against a live gateway with a
virtual device, with telemetry, charts, controls, chat and the event feed all
updating over the WebSocket; checked at 375 px and desktop with no overflow;
a light command round-tripped through MQTT and came back acked.

---

### T11 — AI assistant (LLM)

**Tier: T2, including one live call.**

DeepSeek via its OpenAI-compatible API, with a tool-calling loop bounded by a
round budget. Model name and API key are environment variables.

Two guards that are not prompt-level:

* **Round budget.** On exhaustion the model is asked for a plain-language
  wrap-up with **no tools attached**, so it cannot keep acting.
* **Confirmation gate.** `create_automation` and `delete_automation` return a
  `pending_confirmation` rather than executing; only an explicit
  `POST /api/ai/chat/confirm` runs them. The gate is in the gateway, not the
  prompt, so the model cannot talk its way past it.

The assistant is also forced to be honest: a tool result carries
`acknowledged: false` when a device did not confirm, and the reply says
"CHƯA được thiết bị xác nhận" rather than claiming success.

*Verified:* 37 tests against a scripted provider covering the loop, tool-result
feedback, malformed arguments, provider errors (401/402/429/500), the
confirmation gate and the round budget — **plus one real call to the live
DeepSeek API**, which turned "Bật đèn màu đỏ giúp mình" into
`set_light(state=on, color=đỏ)`, acknowledged by the device over MQTT.

---

### T12 — Vietnamese speech recognition

**Tier: T3 for the model, T2 for the pipeline.**

PhoWhisper (`vinai/PhoWhisper-small`) through `transformers`' ASR pipeline,
loaded lazily on first transcription so the gateway starts in seconds on a
laptop with nothing cached. ffmpeg converts the browser's WebM/Opus to 16 kHz
mono WAV; a WAV already in that form passes straight through.

The uploaded file is deleted as soon as it is transcribed — no retained voice
recordings — and that deletion is asserted by a test.

The transcript is returned for review, **not** executed. A misheard sentence
should not actuate hardware.

*Verified:* 26 tests covering upload limits, rejected formats, the 503 path
when the model is absent, deletion of the upload, and the real
`_prepare_audio` pass-through using a genuine 16 kHz WAV.
*Not verified:* PhoWhisper's accuracy on real Vietnamese speech. The model has
not been downloaded or run here; the `stt` extra pulls several gigabytes.

---

### T13 — CoreIOT platform

**Tier: T2, and the platform → controller command path is T1.** Promoted from
T3 on 2026-11-24: the gateway has now connected to the live `app.coreiot.io`
tenant, so "never run against the thing it targets" no longer applies. Later
the same day a command issued by the platform was acknowledged by a physical
ESP32, which is T1 for that path. What stays T3 is the actuator's *physical
effect* — the fan motor does not spin (`docs/HARDWARE_TESTING.md`).

ThingsBoard device API: telemetry, attributes and an RPC request/response
round trip. The RPC method table is **closed** — an unknown method is refused
rather than forwarded, and an ambiguous `setValue` is refused rather than
guessed.

*Verified:* 50 tests covering the method table (including that `reboot`,
`eval`, `exec` and `__init__` are all refused), parameter coercion across the
shapes ThingsBoard widgets send, provenance (`issued_by == "coreiot"`), and
that `handle_rpc` never raises.
*Also verified, against the live platform:* MQTT CONNACK Success on
`app.coreiot.io:1883`, QoS-1 PUBACKs for telemetry and attributes, an inbound
`v1/devices/me/attributes/response/1` frame (traffic is two-way), HTTPS
telemetry and attributes both 200, and the gateway's own bridge forwarding 21
telemetry frames in 80 s with `last_error: null`. Numbers in
`docs/TEST_RESULTS.md`.
*Also verified from the platform side:* a dashboard built in the live tenant
renders the real board's readings, and RPC calls issued by the platform reach
`CoreIotBridge` (`rpc_received` 0 → 3). `getValue` returned real device state;
an unknown method was refused with the supported list, against the live
platform rather than a local broker.
*Also verified, platform-side automation (the rule engine):* a rule chain
built in the live tenant — `docs/coreiot/rulechain-homepilot-smart-rules.json`
— decides two things without the browser open, and both were observed firing on
real sensor readings at 32 °C ambient:

| Rule | Observed |
|---|---|
| `temperature_c > 30` → alarm `High temperature` (MAJOR) → RPC `setFanState true` | 4 transitions, each `ack_status: applied`, ~0.5 s alarm → command |
| the same alarm → WEB notification to the tenant admin | delivered: *"Thiet bi IOT_Assignment: nhiet do 32.03 do C, vuot nguong 30 do..."* — a real measured value, substituted |
| `motion == true && light_raw < 500` → alarm `Motion in the dark` (MINOR) → RPC `setLightState true` | fired, `ack_status: applied` |
| one command per transition rather than per telemetry burst | 335 telemetry messages produced 11 RPCs |

The schema was read out of the running platform before anything was written —
component descriptors for every node class, and a stock notification template
for the placeholder syntax — rather than guessed. Two findings that cost real
time are written down in `docs/COREIOT_SETUP.md` section 6: a notification
node's `templateId` is an entity-id object and a bare UUID string fails only at
node start, and `debugMode` is ignored in favour of `debugSettings`, whose
window the platform silently clamps.

*Not verified:* **an actuator actually moving.** A command from the platform now
reaches the controller and is acknowledged, but `ack_status: applied` is the
ESP32 reporting that it set the pin — not a measurement of airflow or light.
See `docs/COREIOT_SETUP.md` and `docs/HARDWARE_TESTING.md`.

---

## Additional requirements

### N01 — Anomaly detection

**Tier: T2, on synthetic data.**

Isolation Forest over rolling-window features with a deterministic
plausibility-rule guard in front. The rules catch what a learned model is bad
at (humidity > 100 %, out-of-range temperature, a value that has not changed
for N samples); the forest catches the rest.

Measured on **synthetic faults** — stated as such, because synthetic results
are not real-world performance:

```
recall by fault kind: spike 1.00, flatline 0.56, impossible_humidity 1.00,
                      sensor_dropout 1.00, heat_event 1.00
forest-only ROC-AUC:  0.94
```

Flatline recall of 0.56 is reported rather than tuned away. It started at 0.00
— a frozen reading is perfectly normal to a point-wise model — and run-length
features brought it to 0.56. Real sensor faults will not look like these.

### N02 — Automation rules

**Tier: T2.**

A small DSL (`{all|any|not|{metric, op, value}}`) with edge triggering,
three-valued evaluation (a condition over a missing reading is *unknown*, not
false), and a re-trigger window. Rules can be created from the dashboard, or in
Vietnamese through the assistant — which routes through the confirmation gate.

---

## Summary

| Item | Implemented | Tier | Blocker to T1 |
|---|---|---|---|
| T06 MQTT | Yes | **T1** | — (two ESP32-S3 boards on the broker over Wi-Fi) |
| T07 Sensors | Yes | **T1** | — (DHT20, LDR and PIR all producing real readings) |
| T08 Actuators | Yes | T3 (command path **T1**) | An actuator physically responding; the motor rail is the suspect |
| T09 Gateway | Yes | T2 | — (no hardware dependency) |
| T10 Dashboard | Yes | T2 | — (no hardware dependency) |
| T11 LLM | Yes | T2 + live call | — |
| T12 Vietnamese STT | Yes | T3 | Model download; real speech |
| T13 CoreIOT | Yes | **T2** (command path to the controller **T1**) | — (telemetry, dashboard, RPC and a rule chain with threshold alarms + notifications all run against the live tenant; the fan motor still does not spin) |
| N01 Anomaly detection | Yes | T2 (synthetic) | Real fault data |
| N02 Automation | Yes | T2 | — |
