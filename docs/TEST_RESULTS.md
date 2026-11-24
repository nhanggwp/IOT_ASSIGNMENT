# Test results

```
291 passed in 390.37s (0:06:30)
```

Run with `pytest -q` on macOS 14 (Darwin 24.6.0), Python 3.13, against a real
in-process `amqtt` broker. No failures, no errors, no warnings.

| File | Tests | Covers |
|---|---:|---|
| `test_coreiot.py` | 50 | ThingsBoard RPC table, parameter coercion, provenance, honesty on failure |
| `test_contracts.py` | 47 | Envelope, every message type, validation ranges, round-trips |
| `test_ml.py` | 43 | Anomaly detection: plausibility rules, forest, measured recall |
| `test_llm.py` | 37 | DeepSeek tool loop, confirmation gate, round budget, provider errors |
| `test_automation.py` | 30 | Condition DSL, edge triggering, three-valued evaluation |
| `test_stt.py` | 26 | Upload limits, formats, deletion of audio, unavailable path |
| `test_api.py` | 24 | REST surface, 202-on-unacknowledged, audit trail |
| `test_websocket.py` | 12 | Snapshot, fan-out, disconnect isolation, slow-consumer drop |
| `test_mqtt_integration.py` | 12 | QoS 1, retained state, wildcards, Last Will |
| `test_frontend_contract.py` | 7 | Dashboard constants against the real backend |
| `test_e2e.py` | 3 | The 10-step end-to-end flow, plus two honesty cases |

---

## The tests run against a real broker

The integration tests start an **in-process `amqtt` broker** on a free port.
They are not mocked. QoS 1 delivery, retained-message replay on CONNACK,
wildcard subscriptions and Last-Will are genuinely exercised, with no Docker
and no system mosquitto required.

This matters because nearly all the subtle behaviour in this system — ack
correlation, retained-state recovery, LWT-driven offline detection — exists
only at the broker boundary. A stubbed client would test none of it.

---

## The end-to-end flow

`test_e2e.py` runs the specified ten steps as one test and prints what happened:

```
0. dashboard connected and received a snapshot
1-2. sensor published 27.89C over MQTT
3. gateway updated the registry and wrote to SQLite
4. dashboard received the reading by WebSocket and REST
5-6. audio uploaded and transcribed as 'bật đèn màu xanh'
7. the model chose set_light(state=on, color=xanh)
8-9. command travelled over MQTT; the device acked it
9. the virtual ESP32's LED is ON and blue
10. dashboard shows light=on #0000ff, confirmed by the device
+  audit log: set_light by llm, applied in 0 ms
```

It asserts `device.commands_handled == 1` — proving the command really
travelled over MQTT and was applied by the device, rather than the gateway
writing its own registry. That assertion is the mechanical guarantee behind
the project's central rule.

Two further cases check the system is honest when things go wrong:

* **No device connected** → the assistant reports `acknowledged: false`,
  `status: "timeout"`, and does not claim success.
* **A stuck sensor** → the anomaly reaches both the WebSocket and the events
  table, instead of being averaged away.

---

## Measured anomaly-detection quality

**On synthetic faults.** Stated as such because synthetic results are not
real-world performance:

```
recall by fault kind:  spike               1.00
                       flatline            0.56
                       impossible_humidity 1.00
                       sensor_dropout      1.00
                       heat_event          1.00
forest-only ROC-AUC:   0.94
```

Flatline recall of 0.56 is reported rather than tuned away. It began at 0.00 —
a frozen reading is perfectly normal to a point-wise model — and run-length
features brought it to 0.56. Real sensor faults will not look like these
synthetic ones.

---

## Firmware

Eight board/peripheral combinations compile:

| Node | Environment | RAM | Flash |
|---|---|---:|---:|
| sensor | `yolo_uno_s3` | 14.9 % | 30.9 % |
| controller | `yolo_uno_s3` | 15.3 % | 33.3 % |

plus `generic_s3`, `esp32dev`, and the WS2812 and relay-fan variants.

The compile-time pin guards were verified by **deliberately breaking the pin
map three ways** and confirming each `_Static_assert` fired with its own
message.

---

## Bugs these tests found

Written down because a test that has never failed has not proved much.

| Bug | Found by |
|---|---|
| `parse_color("ultraviolet sparkle")` returned purple — bare substring match hit `violet` inside the word | `test_llm.py` colour parsing |
| Empty assistant bubble on a truncated turn | `test_llm.py` round budget |
| `sqlite3.ProgrammingError` on **every** shutdown — untracked fire-and-forget MQTT handler tasks outliving lifespan | shutdown noise across the suite |
| A closed browser tab held its WebSocket subscriber for up to 25 s | `test_websocket.py` subscriber release |
| Retained messages leaking between tests, so two tests passed alone and failed in the suite | `test_coreiot.py` `getValue` |
| Four colour swatches previewed a hex the parser never produces (`vàng` drawn `#ffff00`, resolved `#ffdc00`) | `test_frontend_contract.py` |
| Turning on a light whose stored colour was black left it reported "on" and physically dark | manual dashboard run |
| 42 px horizontal overflow at 375 px — grid items' default `min-width: auto` | manual dashboard run |

---

## Verified by hand, outside the suite

* The dashboard rendered against a live stack (dev broker + gateway + virtual
  ESP32): telemetry, chart, controls, chat and event feed all updating over the
  WebSocket.
* A light command issued from the UI round-tripped through MQTT and came back
  `applied`, with `command_count` on the device incrementing.
* **One real call to the live DeepSeek API**: "Bật đèn màu đỏ giúp mình" →
  `set_light(state=on, color=đỏ)` → acknowledged by the device.
* No horizontal overflow at 375 px or desktop, measured in the browser.
* `npm audit`: 0 vulnerabilities (after moving off Next 15.1.6).
* **All three container images build, and two were run and called.** The
  gateway container reached the mosquitto container and answered
  `/api/system/health` with `"status":"ok"` and `"connected":true`; the web
  container served its static export with HTTP 200 (20844 bytes). The
  simulator image builds but was not run as a container.

---

## What these tests do **not** prove

This is the important half.

* **No physical hardware has been tested.** Not one ESP32, DHT20, LDR, PIR,
  LCD, RGB LED or fan. The firmware compiles; that is all that is claimed.
* **No GPIO assignment is verified.** Every pin is a plausible placeholder.
* **CoreIOT has never connected to a live tenant.** The 50 tests prove the
  payload shapes and the RPC table against a local broker, not that
  `app.coreiot.io` accepts them. `verified_against_live_platform` is `false`.
* **PhoWhisper has not been run.** The model was never downloaded. Transcription
  accuracy on real Vietnamese speech is unknown; the tests use a deterministic
  stand-in and verify the *pipeline*, not the model.
* **Anomaly numbers are synthetic.** See above.
* **No load, soak or multi-device testing.** One virtual device at a time.
* **No security testing.** The development posture is anonymous MQTT, no TLS,
  no gateway authentication.

---

## Reproducing

```bash
pip install -e ".[dev]"
pytest -q                      # all 291
pytest -q tests/test_e2e.py -s # the end-to-end flow, with its printout
pytest -q tests/test_ml.py -s  # the measured anomaly numbers

cd firmware/sensor_node && pio run -e yolo_uno_s3
```
