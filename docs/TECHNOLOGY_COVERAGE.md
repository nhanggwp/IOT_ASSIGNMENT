# Technology coverage

How each course technology element is implemented, and — separately — **how
far it has actually been verified**. The two are not the same, and conflating
them is the thing this document exists to prevent.

Headings use the **course's official codes** (T01–T15, N01–N07), the same codes
the report's Technology Element Self-Assessment Table uses. Earlier versions of
this file used home-made codes (T06 = MQTT, T07 = sensors, T13 = CoreIOT) that
collided with the official ones; those are gone. Items we do not claim are not
listed under a code.

## Verification levels

Named V1–V4 so they cannot be mistaken for course codes.

| Level | Meaning |
|---|---|
| **V1 — Verified on real hardware / live platform** | Run on the physical boards or the live CoreIOT tenant and observed to work. |
| **V2 — Verified in software** | Exercised by automated tests against a real broker / real API, with no hardware. |
| **V3 — Implemented, unverified** | The code exists and builds, but has never run against the thing it targets. |
| **V4 — Not implemented** | Absent. |

## Claimed items at a glance

| Code | Item | Points | Level | What is still missing |
|---|---|---|---|---|
| T06 | ESP-NOW | 1.5 | **V1** (fan driven by a local rule seen spinning) | R1/R2 (motion + dark) and R4 not yet exercised at the bench |
| T07 | On-device web server (local display and control) | 1.0 | **V1** | — |
| T08 | Local IoT Gateway (PC) | 1.0 | **V1** | — |
| T09 | AI on the Gateway | 1.0 | **V1** for detection on real readings and delivery to the live tenant; model quality measured on **synthetic** data only | — |
| T10 | Gateway Dashboard | 1.0 | V2 | — (no hardware dependency) |
| T11 | CoreIOT Dashboard | 1.0 | **V1** | — |
| T12 | CoreIOT RuleChain | 1.0 | **V1** | — |
| T13 | Alert Notifications | 0.5 | **V1** | — |
| T14 | OTA Firmware Update (CoreIOT) | 2.0 | **V1** | — |
| T15 | IoT Gateway on CoreIOT synchronized with the local IoT Gateway | 2.0 | **V1** | — |
| N01 | LLM assistant | bonus | V2 + one live call | — |
| N02 | Vietnamese voice (STT) | bonus | V3 for the model, V2 for the pipeline | Real speech through PhoWhisper |

ΣTechnology is capped at 8. The claimed items above add to more than that, so
not every one has to land.

---

## T06 — ESP-NOW

**Level: V1** as of 2026-12-03, on two ESP32-S3 boards (Yolo UNO sensor node,
Yolo:Bit S3 controller).

Two-way and broker-free. The sensor node sends a packed `SensorFrame` (magic,
version, type, seq, fixed-point readings with explicit "absent" values) every
2 s and immediately on a motion edge. The controller runs four rules on it —
motion + dark → light on, 60 s idle → that light off, > 30 °C → fan on,
< 28 °C → that fan off — and answers each frame with a `StateFrame` that
echoes the sensor's seq, so the sensor logs the round-trip time and delivery
ratio. Both sides learn each other's MAC from the first frame and switch from
broadcast to unicast. Wire format: `firmware/shared/homepilot_espnow.h`.

Rules never fight the rest of the system: an MQTT command or a local `/light`
`/fan` call holds that actuator for 5 min, and a rule only switches off what a
rule switched on. Rule-driven changes are published as retained state, so the
dashboard and CoreIOT see them. Runtime switch: `GET /rules?enabled=0|1`.

*Verified on hardware* (`docs/HARDWARE_TESTING.md` §10a, 239 s capture):
peer discovery and the switch to unicast; `sent=105 replies=104 send_fail=0
bad=0`; RTT median 4 ms, p95 9 ms, max 17 ms; with the MQTT broker stopped
for 91 s the link carried on (46 replies, median 4 ms); and R3 (`31.8 °C >
30 °C → fan ON`) fired on the controller before either board had joined Wi-Fi.
*Physical effect observed:* with the controller reporting `fan: on, speed 100,
fan_owner: rule, last_rule: hot_fan_on` (sensor at 32.02 °C), the fan motor was
seen spinning at the bench — the whole chain sensor → ESP-NOW → local rule →
fan ran without the gateway deciding anything.
*Not yet exercised:* R1/R2 (needs someone at the PIR and LDR; the LED module is
not plugged in yet) and R4 (needs the room under 28 °C).

---

## T07 — On-device web server (local display and control)

**Level: V1** as of 2026-12-03, on the Yolo:Bit S3 controller.

`GET /` on the controller serves a self-contained HTML page from flash (no CDN,
no gateway, no internet): live temperature, humidity, light and motion as
received over ESP-NOW, the age of the last frame, light and fan on/off buttons,
a fan-speed slider, and the local-rule switches. It refreshes every 2 s by
calling the same JSON endpoints a script would use — `/status`,
`/light?state=&r=&g=&b=`, `/fan?state=&speed=`, `/rules?enabled=|release=` —
so the page and curl always agree. Colours and shapes follow the design system;
fonts fall back to system ones because the board serves no font files.

*Verified on hardware:* the page rendered with the board's real readings
(31.8 °C, 63 %), and its fan buttons switched the fan state OFF and back ON,
with the change reflected on the page from `/status`.

---

## T08 — Local IoT Gateway (PC)

**Level: V1.** The gateway has run in `MOCK_MODE=false` against both boards:
it ingests the sensor node's telemetry, commands the controller and receives
its acks and retained state, and forwards to CoreIOT / receives CoreIOT RPCs.

FastAPI with an app factory and `lifespan`, `paho-mqtt` 2.x bridged into
asyncio, SQLite in WAL mode behind a single connection and lock, an async event
bus with bounded per-subscriber queues, command correlation with timeouts, and
an audit log recording `issued_by` and latency for every command. REST and
WebSocket surfaces are covered by tests that run the real app through
`httpx.ASGITransport` and a real in-process uvicorn respectively.

Liveness: a retained `status` plus the broker's Last Will, and a silence sweep
that applies only to devices that publish on their own. The controller only
speaks when spoken to, so its silence carries no information; a command that
times out marks it unresponsive instead (`tests/test_registry_liveness.py`).
That was a real bug found on hardware: a healthy controller was reported
offline 90 s after the last command.

### Supporting parts (not separately claimed)

**MQTT contract** (`docs/MQTT_CONTRACT.md`): QoS 1 throughout, retained
`state` and `status`, LWT per device, wildcard subscriptions, `command_id`
de-duplication on both sides. Tested against a real in-process `amqtt` broker,
and run between two physical boards over Wi-Fi.

**Sensor node** (V1): Yolo UNO ESP32-S3, DHT20 on I²C SDA **GPIO11** / SCL
**GPIO12**, LDR on **GPIO4**, PIR on **GPIO6**. Five FreeRTOS tasks; the DHT20
driver is written from the datasheet (CRC-8 poly `0x31` init `0xFF`) and never
returns the last good value on failure. Seen once: a single `ldr: fault` at
`seq=78`, likely a loose Grove connector. On 2026-12-03 the LDR read a steady
~4087–4089 (near full scale), which is worth re-checking with the connector
reseated before trusting the light rule.

**Controller actuators** (command path V1; fan V1, light and LCD unobserved): the
Yolo:Bit S3 acks commands from the web UI, CoreIOT dashboard and RuleChain.
`/status` reports the pins it compiled with (`fan_pwm: 1`, `ws2812: 21`,
`i2c_sda: 11`, `i2c_scl: 12`) and `fan_pwm_attached: true`. **The fan has been
observed spinning** (2026-12-03) while the firmware reported it on — earlier
runs, where it did not, are recorded in `docs/HARDWARE_TESTING.md` §12. The fan
pin drives a driver input, never a motor (`docs/HARDWARE_WIRING.md`). The LED
module is not plugged in yet, so the light remains unobserved.

**Automation DSL** (V2): `{all|any|not|{metric, op, value}}` with edge
triggering, three-valued evaluation and a re-trigger window.

---

## T09 — AI on the Gateway

**Level: V1** as of 2026-12-03. The detector runs on every sample in the
telemetry pipeline, and its verdict reaches the live CoreIOT tenant.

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

Flatline recall of 0.56 is reported rather than tuned away.

**Results to the server.** Every scored sample's verdict goes to CoreIOT as
telemetry keys on the gateway device — `is_anomaly` and `anomaly_score` always,
`anomaly_reason` and `anomaly_severity` on a positive verdict — in the **same**
telemetry message as the readings. A first version sent the verdict as a
message of its own; the live RuleChain read its missing `temperature_c` as
"not hot", cleared the temperature alarm and turned the fan off, then the next
sample raised it again (fan flapping in same-millisecond on/off pairs, one
notification per sample). `tests/test_anomaly_upstream.py` pins one message
per sample, each carrying the readings. Positive verdicts are also logged as
events and published on the local `homepilot/anomaly` topic.

*Verified on the live tenant (2026-12-03):* with the real sensor board feeding
the gateway, every `temperature_c` point stored on device `IOT_Assignment`
after the gateway started carried `is_anomaly` and `anomaly_score` at the same
timestamp (e.g. `32.05 °C` / `0.15122` / `false` at 19:31:14), with no alarm
churn and no stray RPC. *Detected on real data:* the plausibility guard flagged
the real board as "cảm biến đứng yên: 7…11 mẫu liên tiếp không đổi" (severity
`critical`) — a stuck-channel verdict on real readings, consistent with the LDR
sitting near full scale; which channel tripped it is not logged.
*Positive verdicts, end to end (2026-12-03, breath on the DHT20):*

| Time | Reading | Verdict stored on CoreIOT |
|---|---|---|
| 19:33:19–24 | 32.11 °C, unchanged for 7–8 samples | `critical` "cảm biến đứng yên…" — **likely a false positive**: a still room repeats to 0.01 °C |
| 19:33:29 | 33.59 °C | `warning` "mẫu bất thường so với lịch sử", score −0.030 |
| 19:33:34 | 32.95 °C / 87.1 % | `warning`, score −0.044 |
| 19:33:39 | 33.38 °C / 89.0 % | `warning`, score −0.035 |
| 19:33:45 | 33.29 °C / 84.5 % | `warning`, score −0.053 |
| 19:33:49 | 32.97 °C / 71.5 % | `warning`, score −0.018 |
| 19:34:09 | 32.77 °C / 63.2 % | `is_anomaly: false`, score 0.054 — back to normal |

Each positive point carried `anomaly_reason` and `anomaly_severity` at the
same timestamp as `temperature_c`, and no temperature alarm was created or
cleared during the test. Where to see it: CoreIOT → Devices →
`IOT_Assignment` → Latest telemetry (keys `is_anomaly`, `anomaly_score`,
`anomaly_reason`, `anomaly_severity`); locally, the gateway log and
`GET /api/telemetry/events`.
The detector's *quality numbers* above remain synthetic.

---

## T10 — Gateway Dashboard

**Level: V2.**

Next.js App Router, React 19, Tailwind v4. Applies the design system exactly:
mist/surface/ink/cyan/purple/pink, Fraunces over DM Sans, 30 px cards, 48–52 px
pill buttons. No optimistic updates, absent readings render as "—", stale
readings are labelled, and MOCK/REAL is in the header.

*Verified:* build and typecheck clean; rendered against a live gateway with
telemetry, charts, controls, chat and the event feed updating over the
WebSocket; checked at 375 px and desktop; a light command round-tripped
through MQTT and came back acked.

---

## T11 — CoreIOT Dashboard

**Level: V1.** A dashboard in the live `app.coreiot.io` tenant renders the real
sensor board's readings, and its switch widgets issue RPCs that reach
`CoreIotBridge` and the physical controller (`ack_status: applied`).

The bridge speaks the ThingsBoard device API (telemetry, attributes, RPC
request/response). The RPC method table is **closed** — an unknown method is
refused, an ambiguous `setValue` is refused rather than guessed. 50 tests cover
the method table, parameter coercion across widget shapes, provenance
(`issued_by == "coreiot"`) and that `handle_rpc` never raises. Live numbers in
`docs/TEST_RESULTS.md`. Cloning a widget requires fixing its
`targetDevice.deviceId`.

---

## T12 — CoreIOT RuleChain

**Level: V1.** A rule chain in the live tenant —
`docs/coreiot/rulechain-homepilot-smart-rules.json`, 17 nodes (15 when the table below was measured) — decides
without the browser open, and both rules fired on real readings:

| Rule | Observed |
|---|---|
| `temperature_c > 30` → alarm `High temperature` (MAJOR) → RPC `setFanState true` | 4 transitions, each `ack_status: applied`, ~0.5 s alarm → command |
| `motion == true && light_raw < 500` → alarm `Motion in the dark` (MINOR) → RPC `setLightState true` | fired, `ack_status: applied` |
| one command per transition rather than per telemetry burst | 335 telemetry messages produced 11 RPCs |

The RPC is gated on the alarm node's `Created` output, so the alarm is the
de-bounce. Schema, metadata-vs-body placeholders and the `debugSettings`
pitfalls are written down in `docs/COREIOT_SETUP.md` §6.

*Changed 2026-12-07:* the second rule used the same condition as the
board's own offline rule (R1, T06: motion and `light_raw < 500`), so on camera
the two could not be told apart. It is now `humidity_pct > 82` → alarm
`High humidity` (MINOR) → `setLightColor` `{"color": "#0000FF"}`, and clearing
the alarm sends `setLightState false`. The second row of the table above was
measured on the old motion-and-dark rule. The humidity rule was then run on
the live tenant with the board's local rules disabled
(`/rules?enabled=0`), reading the controller's state through the gateway:
humidity 82.51 % → light on `0,0,255`; 30.98 °C → fan on; 29.59 °C → fan off
(10 s later); humidity 81.67 % → light off. Four RPCs, one per alarm
transition.

*Known sensitivity:* the temperature filter treats a message **without**
`temperature_c` as false, so any telemetry message that lacks it clears the
alarm and turns the fan off. The gateway now never sends such a message (see
T09); a more defensive chain would route "key absent" to neither branch.

---

## T13 — Alert Notifications

**Level: V1.** The `High temperature` alarm also drives a `TbNotificationNode`
that delivered a WEB notification to the tenant admin carrying the real
measured value: *"Thiet bi IOT_Assignment: nhiet do 32.03 do C, vuot nguong 30
do..."*. The telemetry is lifted into metadata before the alarm node so the
`${temperature_c}` placeholder survives it; `templateId` is an entity-id
object, not a bare UUID.

*Added 2026-12-07:* the same template now also has an EMAIL delivery method
(subject and body carry `${temperature_c}` and `${humidity_pct}`) to the
tenant administrators. The tenant offers WEB, EMAIL, MICROSOFT_TEAMS and
MOBILE_APP; SMS is not available. No email has been observed in an inbox yet.

---

## T14 — OTA Firmware Update (CoreIOT)

**Level: V1.** This is CoreIOT's
own OTA (ThingsBoard OTA updates): the package is uploaded to CoreIOT and
assigned to the controller's device there; the board polls the shared
attributes and downloads over HTTPS from `/api/v1/{token}/firmware`. There is
no ArduinoOTA or self-hosted update server.

Client: `firmware/controller_node/src/controller_ota.cpp`. Dual-slot
`esp_ota_*`; checks title, a newer `1.N` version, size, SHA256, an identity
marker embedded in the binary (board + version) and the ESP image itself
before switching the boot slot; the expected version is kept in NVS so the
board reports `fw_state` `UPDATED` (or `FAILED`) after the reboot.
Telemetry: `current_fw_title`, `current_fw_version`, `fw_state`, `fw_error`.

Targets on the course platform (ESP32-S3): `yolobit_ota_usb` (1.0) and
`yolobit_ota_wifi` (1.1) for the Yolo:Bit S3, 16 MB, `default_16MB.csv`
(two 6.25 MB app slots). The two images are the same program except that
1.1 shows the light purple for two seconds at boot, so the reboot after an
update is visible on camera. Package title `HomePilot-controller-yolobit_s3`; the
board tag is in the title and the marker, so an ESP32-classic package
(`ota_usb`/`ota_wifi`, kept) is refused by the S3 and vice versa. Steps:
`docs/coreiot/OTA_T14.md`.

*Verified on hardware (2026-12-03):* `yolobit_ota_usb` flashed over USB, boots,
reports firmware `1.0` on `/status` and prints its identity marker
`HomePilot:T14:controller:yolobit_s3:1.0!`. A device `HomePilot-Controller`
exists in the tenant for it.
*Verified on the live tenant (2026-12-07):* package
`HomePilot-controller-yolobit_s3` 1.1 uploaded and assigned to
`HomePilot-Controller`; the board, running 1.0 on mains power with no USB
data connection, picked it up and reported `fw_state` QUEUED / INITIATED
22:59:54, DOWNLOADING 23:00:00, DOWNLOADED 23:00:24, VERIFIED 23:00:27,
UPDATING 23:00:30 and UPDATED 23:00:45, with `current_fw_version` `1.1`. The
purple boot flash was filmed, and the local dashboard's firmware chip moved
from v1.0 to v1.1 when the rebooted node announced itself.

---

## T15 — IoT Gateway on CoreIOT synchronized with the local IoT Gateway

**Level: V1.** With `COREIOT_GATEWAY_MODE=true` the local gateway also speaks
the ThingsBoard **Gateway MQTT API** on its existing CoreIOT connection, so each
ESP32 node shows up on the platform as a device of its own instead of being
folded into the one gateway device
(`gateway/homepilot_gateway/coreiot/client.py`, `services/telemetry.py`,
`coreiot/bridge.py`).

| Local event | CoreIOT topic | Payload |
|---|---|---|
| Node comes online (`homepilot/devices/status`) | `v1/gateway/connect`, then `v1/gateway/attributes` | `{"device": "esp32-controller-01", "type": "HomePilot controller node"}`, then `{ip, role}` |
| Sensor sample | `v1/gateway/telemetry` | readings + anomaly verdict + RSSI, one point per sample |
| Controller state | `v1/gateway/attributes` + `v1/gateway/telemetry` | `light_on`, `fan_on`, `fan_speed` |
| Node drops (LWT) | `v1/gateway/disconnect` | `{"device": ...}` |
| RPC from a node's dashboard | `v1/gateway/rpc` (in), reply on the same topic | `{"device", "id", "data"}` |

An RPC names its device and acts on **that node only**: a fan or light command
is sent to that controller over MQTT and waits for its ack; a sensor node
answers `getTelemetry` / `getValue` and refuses actuator methods; a device the
gateway has never seen is refused. After a reconnect every known node is
announced again, so the platform does not show them offline.

The single-device flow on `v1/devices/me/*` is kept as it is, which keeps the
dashboard, rule chain and alarms of T11–T13 working unchanged. The mode is off
by default.

*Verified:* 11 tests in `tests/test_coreiot_gateway.py` against a real broker
standing in for CoreIOT — wire format of connect / telemetry / attributes /
disconnect, the RPC round trip with its id, malformed RPCs dropped, nothing on
`v1/gateway/*` when the mode is off, replay on reconnect, and per-node routing.
*Verified on the live tenant (2026-12-08):* with "Is gateway" set on
`IOT_Assignment` and the mode on, CoreIOT created `esp32-sensor-01` (type
`HomePilot sensor node`) and `esp32-controller-01` (type `HomePilot controller
node`) on their own. The sensor's readings arrived as that device's telemetry,
and the controller's `light_on` / `fan_on` / `fan_speed` as its. Two-way RPC
`setLightState` to `esp32-controller-01` from the platform's REST API came
back `acknowledged: true, status: applied` in about 0.4 s, and a switch widget
bound to `esp32-controller-01` on the HomePilot dashboard turned the board's
light on and off.

---

## N01 — LLM assistant

**Level: V2, plus one live call.** DeepSeek through its OpenAI-compatible API, a
tool-calling loop bounded by a round budget (on exhaustion the model wraps up
with no tools attached), and a confirmation gate in the gateway —
`create_automation` / `delete_automation` return `pending_confirmation` and run
only on `POST /api/ai/chat/confirm`. A tool result carries `acknowledged:
false` when the device did not confirm, and the reply says so. 37 tests against
a scripted provider, plus a real call that turned "Bật đèn màu đỏ giúp mình"
into `set_light(state=on, color=đỏ)`, acknowledged over MQTT.

## N02 — Vietnamese voice (STT)

**Level: V3 for the model, V2 for the pipeline.** PhoWhisper
(`vinai/PhoWhisper-small`) loaded lazily; ffmpeg converts WebM/Opus to 16 kHz
mono WAV; the upload is deleted after transcription (asserted by a test); the
API returns the transcript and does not execute it; the dashboard then sends it
straight to the assistant, which maps near-miss transcriptions onto the device
command they resemble and asks back when unsure. 26 tests. PhoWhisper's
accuracy on real Vietnamese speech has not been measured here.
