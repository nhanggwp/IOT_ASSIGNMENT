# HomePilot AI

An LLM-powered, voice-controlled smart home: ESP32 nodes publish sensor data
over MQTT, a Python gateway owns the state, and a Vietnamese assistant turns
speech into commands that are only ever reported as done once a device says so.

```
ESP32 sensor ─┐                        ┌─ Next.js dashboard (REST + WebSocket)
              ├─ MQTT broker ─ Gateway ─┤
ESP32 ctrl ───┘   (QoS 1)     (FastAPI) ├─ DeepSeek assistant (tool calling)
                                        ├─ PhoWhisper (Vietnamese STT)
Virtual ESP32 ─┘ (MOCK_MODE=true)       ├─ Isolation Forest anomaly detection
                                        └─ CoreIOT / ThingsBoard bridge
```

---

## The rule everything follows

> **The gateway's view of a device changes only when a message from that device
> arrives over MQTT.**

No REST handler, no LLM tool and no automation ever writes device state
directly. They publish a command and wait to be told what happened. If nothing
answers, the API returns `202` with `acknowledged: false` and the dashboard
says *"đã gửi, chưa được xác nhận"* — sent, not confirmed.

That is also what makes `MOCK_MODE` meaningful: swapping a Python simulator for
a real ESP32 changes the device, not one line of backend logic.

---

## Current status

| | |
|---|---|
| Tests | **319 passing**, 1 skipped, 0 failing |
| Firmware | Compiles for **8 board/peripheral combinations** |
| Hardware | **Both nodes run on real boards.** Sensor node on a Yolo UNO: DHT20, LDR and PIR all reporting live values. Controller node on a Yolo:Bit S3: commands arrive and are acknowledged, and it reports the pins it compiled with. **The fan has been seen spinning**, switched on by the ESP-NOW local rule; the LED module is not plugged in yet |
| CoreIOT | **Live tenant, end to end.** Dashboard shows the real board's readings; a rule chain on the platform raises an alarm at 30 °C, sends a notification carrying the measured value, and issues the fan command itself — the controller acknowledges it |
| PhoWhisper | Run: mean WER **0.125** on 8 commands (synthetic TTS, never a human voice). Best of four models measured — medium, wav2vec2 and whisper-large-v3-turbo all scored worse |
| DeepSeek | Verified with a **real API call** |

`docs/TECHNOLOGY_COVERAGE.md` states the verification tier of every
requirement. The sensor path, the command path and CoreIOT are measured, not
asserted. What is still unrun is the last centimetre: **an actuator physically
responding.** A command reaches the board and the board says it set the pin;
nothing has been observed to move or light up, and the documentation says so
everywhere it matters. Real hardware found eight bugs the test suite could
not — they are listed in `docs/TEST_RESULTS.md`.

---

## Running it

### Quickest path — no hardware, no Docker

Three terminals:

```bash
python -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]"
```

```bash
python scripts/dev_broker.py
```

```bash
MOCK_MODE=true uvicorn homepilot_gateway.main:app --port 8000
```

```bash
python -m homepilot_sim --host 127.0.0.1 --interval 3 --scenario normal
```

Then the dashboard:

```bash
cd frontend && npm install && npm run dev
```

Open <http://localhost:3000>. The header should read **MOCK — thiết bị mô phỏng**
with a live WebSocket, and temperature should update every few seconds.

`scripts/dev_broker.py` is a pure-Python broker for machines without mosquitto.
It is not a production broker; real hardware should use the real one.

### With Docker

```bash
cp .env.example .env          # then add DEEPSEEK_API_KEY
cd infrastructure
docker compose up -d mosquitto          # broker only
docker compose --profile full up -d     # broker + gateway + simulator + web
```

> All three images build and run on this machine: `homepilot-gateway:dev`
> (585 MB), `homepilot-simulator:dev` (582 MB), `homepilot-web:dev` (50.5 MB).
> Verified by starting the gateway container against the mosquitto container --
> `/api/system/health` answered `"status":"ok"` with `"connected":true` on MQTT
> -- and the web container, which served its static export with HTTP 200.
>
> `npm ci` inside the web build failed once on a transient npm-registry network
> error and succeeded unchanged on retry. Retry before changing anything.

### With real hardware

See `docs/HARDWARE_WIRING.md`, then `docs/HARDWARE_TESTING.md`. In short:

```bash
cd firmware/sensor_node && cp src/secrets_example.h src/secrets.h   # then edit
pio run -e yolo_uno_s3 -t upload
```

and set `MOCK_MODE=false` on the gateway.

**Check every pin first.** They are placeholders, not recommendations.

---

## Configuration

Everything through environment variables; `.env` is gitignored and no
credential is ever hardcoded.

```bash
MOCK_MODE=true
MQTT_HOST=localhost
DEEPSEEK_API_KEY=            # absent ⇒ the assistant reports itself unconfigured
DEEPSEEK_MODEL=deepseek-chat
STT_ENABLED=true
COREIOT_ENABLED=false
```

The gateway starts and serves the dashboard whether or not the LLM key, the
STT model or CoreIOT are configured. Optional subsystems report their own
status instead of preventing startup.

Speech recognition needs an extra install — several gigabytes of torch and
transformers:

```bash
pip install -e ".[stt]"
```

Without it, `/api/stt/status` reports `available: false` with a hint and the
dashboard falls back to its text box.

---

## Tests

```bash
pytest -q                      # 301 tests
pytest -q tests/test_e2e.py    # the 10-step end-to-end flow
```

The integration tests run against a **real MQTT broker** — an in-process
`amqtt` instance on a free port — so QoS 1, retained messages, wildcards and
Last-Will are genuinely exercised without needing Docker.

`docs/TEST_RESULTS.md` has the breakdown, including what the tests do *not*
cover.

---

## Repository layout

| Path | What |
|---|---|
| `contracts/` | Message models and topic names; the one source of truth |
| `gateway/` | FastAPI app, MQTT bridge, registry, DB, automation, API |
| `ai/` | DeepSeek agent, PhoWhisper STT, anomaly detection |
| `simulator/` | Virtual ESP32 that is indistinguishable to the gateway |
| `firmware/` | ESP32 sensor and controller nodes (PlatformIO) |
| `frontend/` | Next.js dashboard (static export) |
| `tests/` | 301 tests |
| `infrastructure/` | Docker compose, Dockerfiles, mosquitto config |
| `scripts/` | Development helpers |

## Documentation

| Document | What it covers |
|---|---|
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | Components, why each boundary is where it is, failure behaviour |
| [MQTT_CONTRACT.md](docs/MQTT_CONTRACT.md) | Topics, envelope, every message, QoS and retain rules |
| [HARDWARE_WIRING.md](docs/HARDWARE_WIRING.md) | Pin map, motor safety, pins to keep clear |
| [HARDWARE_TESTING.md](docs/HARDWARE_TESTING.md) | Step-by-step bring-up with expected output |
| [COREIOT_SETUP.md](docs/COREIOT_SETUP.md) | ThingsBoard device setup, RPC table, widgets, the rule chain and threshold notifications |
| [docs/coreiot/](docs/coreiot/) | The rule chain and notification template as exported JSON, ready to import |
| [TECHNOLOGY_COVERAGE.md](docs/TECHNOLOGY_COVERAGE.md) | T06–T13 and N01/N02 with verification tiers |
| [TEST_RESULTS.md](docs/TEST_RESULTS.md) | What passes, what it proves, what it does not |
| [DESIGN_SYSTEM.md](docs/DESIGN_SYSTEM.md) | Dashboard palette, type and shape rules |

---

## Security

* **No secrets in the repository.** `.env`, `firmware/*/src/secrets.h` and
  `firmware/**/.pio/` are gitignored; every commit was scanned before being
  made.
* The only value compiled into the browser bundle is `NEXT_PUBLIC_API_BASE`;
  a test enforces that nothing else named `NEXT_PUBLIC_*` appears in the
  frontend source.
* The development posture — anonymous MQTT, no TLS, no gateway auth — is for a
  trusted lab network only. `docs/ARCHITECTURE.md` lists what to change before
  anything leaves it.

### T14 · Controller firmware update over Wi-Fi

See [CoreIOT OTA setup and hardware demo](docs/coreiot/OTA_T14.md) for the
ESP32 controller (esp32dev profile), the two PlatformIO builds and the evidence to collect.
