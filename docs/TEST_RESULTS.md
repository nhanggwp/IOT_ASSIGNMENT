# Test results

```
330 passed, 1 skipped in 419.40s (0:06:59) — run 2026-12-04
```

Run with `pytest -q` on macOS 14 (Darwin 24.6.0), Python 3.13, against a real
in-process `amqtt` broker. No failures, no errors, no warnings.

| File | Tests | Covers |
|---|---:|---|
| `test_coreiot.py` | 50 | ThingsBoard RPC table, parameter coercion, provenance, honesty on failure |
| `test_contracts.py` | 52 | Envelope, every message type, validation ranges, round-trips |
| `test_ml.py` | 43 | Anomaly detection: plausibility rules, forest, measured recall |
| `test_llm.py` | 37 | DeepSeek tool loop, confirmation gate, round budget, provider errors |
| `test_automation.py` | 30 | Condition DSL, edge triggering, three-valued evaluation |
| `test_stt.py` | 30 | Upload limits, formats, deletion of audio, unavailable path, ffmpeg-free WAV decoding |
| `test_api.py` | 24 | REST surface, 202-on-unacknowledged, audit trail |
| `test_websocket.py` | 12 | Snapshot, fan-out, disconnect isolation, slow-consumer drop |
| `test_mqtt_integration.py` | 13 | QoS 1, retained state, wildcards, Last Will |
| `test_registry_liveness.py` | 9 | Which devices the offline sweep may judge, and an unanswered command as a liveness signal |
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
| `PhoWhisperService` passed a *filename* to the ASR pipeline, which shells out to ffmpeg for every file — so the documented "or send 16 kHz mono WAV" fallback could never work without ffmpeg | first real PhoWhisper run |
| Gateway image created and chowned `/data` but never pointed the settings there, so a bare `docker run` died in lifespan with `PermissionError`; compose set the paths itself and hid it | first real container run |
| Three YoloUNO pins (`FAN_PWM=15`, `FAN_DIR=16`, `PIR=13`) addressed GPIOs the board does not bring out to any header — the fan could never have run | checking the pins against OhStem's variant file |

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

## Measured: PhoWhisper on Vietnamese commands

`vinai/PhoWhisper-small`, CPU, through the project's own `PhoWhisperService`.

**The audio is synthetic.** Eight command phrases were spoken by the macOS
`Linh` (vi_VN) text-to-speech voice at 16 kHz mono. TTS is clean, evenly paced
and free of room noise, so these numbers are an *upper bound*: they show the
model and the pipeline work, and say nothing about a person speaking into a
laptop in a room with a fan running.

| Spoken | Recognised | WER |
|---|---|---|
| bật đèn | bật đèn. | 0.00 |
| tắt đèn | tắt đèn. | 0.00 |
| bật đèn màu đỏ | bật đèn màu đỏ. | 0.00 |
| bật quạt | **bật quà.** | 0.50 |
| tắt quạt | **tát quạt.** | 0.50 |
| nhiệt độ phòng bao nhiêu | nhiệt độ phòng bao nhiêu. | 0.00 |
| giảm độ sáng đèn xuống năm mươi phần trăm | giảm độ sáng đèn xuống năm mươi phần trăm. | 0.00 |
| bật đèn màu xanh lá | bật đèn màu xanh lá. | 0.00 |

Mean WER **0.125** over 8 utterances; 6 of 8 exact. Trailing full stops are
not counted as errors -- the scorer compares alphanumeric words only.

**Both errors land on the same word, `quạt`** -- one of the few nouns the
system actually needs. That is the finding worth keeping: the voice path is
weakest exactly where it matters.

What happens downstream was then measured, not assumed, by posting the
*recognised* strings to a gateway with a live DeepSeek key and a connected
simulated device:

| Sent to the assistant | Result |
|---|---|
| `bật quà.` | `set_fan(state=on)`, applied and acknowledged |
| `tát quạt.` | attempt 1: **no tool call at all**; attempt 2: `set_fan(state=off)`, applied |

So the LLM often recovers from a mis-transcription, **but not reliably**: the
same input produced a different outcome on two consecutive calls at
temperature 0.3. Voice is therefore a convenience path, not a dependable one.
The dashboard nevertheless sends a transcript to the assistant as soon as it
arrives, so that speaking is one step. The trade-off is deliberate: a
mis-transcription can now reach the assistant unreviewed. What limits the
damage is the prompt (say which command was understood, ask back when unsure)
and the confirmation gate on lasting changes such as automations; it does not
make voice reliable.

### Three alternative models were measured. None is better.

Same eight utterances, same scorer, same machine.

| Model | Mean WER | Exact | Total inference | Load |
|---|---|---|---|---|
| **`vinai/PhoWhisper-small`** (in use) | **0.125** | **6/8** | 26.7 s | 6.2 s cached |
| `vinai/PhoWhisper-medium` | 0.312 | 5/8 | 99.4 s | 2045 s |
| `nguyenvulebinh/wav2vec2-base-vietnamese-250h` | 0.338 | 3/8 | **1.6 s** | 140 s |
| `openai/whisper-large-v3-turbo` | 0.368 | 4/8 | 477.5 s | 915 s |

**The model already in use won, and the larger model from the same family was
worse.** PhoWhisper-medium broke a phrase small gets right -- "tắt đèn"
became "tóc đen" -- so size is not the lever here.

Two results need their caveats stated rather than taken at face value:

* `whisper-large-v3-turbo` rendered "năm mươi phần trăm" as "50%". That is
  semantically correct and the scorer counts it as an error, because it
  compares words. Its real error count is 3 of 8, not 4. It is still
  unusable here for a different reason: **~60 s per utterance on this CPU**,
  against 3 s for PhoWhisper-small.
* `wav2vec2` is **roughly 300x faster** than large-v3-turbo and 17x faster
  than PhoWhisper-small, which would matter on constrained hardware. It also
  emits no punctuation or capitalisation and was the least accurate, failing
  even "bật đèn" (→ "bậc đèn").

**The finding that actually matters: every one of the four models produced
"bật quà" for "bật quạt".** Not one got it right. So the weak spot in the
voice path is not a model-size problem and will not be fixed by swapping
checkpoints. Combined with the prompt-conditioning result below, the cheap
options are exhausted: improving this needs fine-tuning on the command
vocabulary, or a rescoring pass that knows the device nouns.

**Sample size: 8 synthetic utterances.** Differences of a few hundredths of
WER between these models mean nothing at this scale. What the run supports is
the ordering at the extremes and the unanimous `quạt` failure, not a precise
ranking.

### Prompt conditioning does not work on PhoWhisper

Whisper can be biased toward an expected vocabulary by passing `prompt_ids`,
which looked like a far cheaper fix for `quạt` than a larger model. It does
nothing here.

Tested twice, because "no improvement" and "never applied" are different
findings and only one of them is about the idea:

1. Through the `transformers` ASR pipeline: output byte-identical, including
   punctuation, with the domain vocabulary, with an absurd prompt
   (`ZZZQQQ XYLOPHONE BANANAPHONE`), and with `quạt` repeated eight times.
   Identical output from an absurd prompt means the prompt is being dropped,
   not that it failed to help.
2. Calling `WhisperForConditionalGeneration.generate` directly with
   `prompt_ids`, bypassing the pipeline: still byte-identical.

So the mechanism is not reachable on this checkpoint -- VinAI's fine-tune
appears not to carry it. Biasing the recogniser toward the command vocabulary
would need a different approach (a rescoring pass, or fine-tuning); it is not
a configuration change.

Timing, same machine, CPU only:

* model load: **676.8 s** first run (downloading ~1 GB), **6.2 s** from cache
* inference: real-time factor **1.8 - 5.7**, i.e. slower than the audio is long

---

## What these tests do **not** prove

This is the important half.

* **No actuator has been tested.** The LED, fan and LCD are still unrun: only
  a sensor node is wired, so nothing with a motor or a display has been driven.
  Sensors *have* now run on a real board -- see "Measured: real hardware".
* **Only the sensor node's GPIOs are verified.** The controller node's pins are
  still unconfirmed placeholders.
* **No actuator has been commanded end to end.** CoreIOT RPC now reaches the
  gateway (`rpc_received` climbed to 3) and `getValue` returned real state, but
  `setLightState` times out: there is no controller node wired, so nothing is
  listening for the command. The path is proven as far as the gateway, no
  further.
* **PhoWhisper has not heard a human.** The model now runs (see below), but
  only on text-to-speech audio. Accuracy on real Vietnamese speech, in a room,
  over a laptop microphone, is still unknown and will be worse.
* **Anomaly numbers are synthetic.** See above.
* **No load, soak or multi-device testing.** One virtual device at a time.
* **No security testing.** The development posture is anonymous MQTT, no TLS,
  no gateway authentication.

---

## Measured: real hardware

Date: 2026-11-24. Board: OhStem Yolo UNO, ESP32-S3-WROOM-1, enumerating as
Espressif VID `0x303a` on `/dev/cu.usbmodem101`. Peripherals wired by the
owner: DHT20, LDR, PIR. This is the project's first physical run; everything
before it was software against a simulator.

Firmware `yolo_uno_s3` built clean and flashed, `Hash of data verified`. The
board joined WiFi (`172.20.10.4`, RSSI -50 to -64) and connected to the broker.

**Sensor readings, sampled off the broker**

| Reading | Range observed | Health flag |
|---|---|---|
| `temperature_c` | 26.05 – 26.12 °C | `dht20: ok` |
| `humidity_pct` | 57.0 – 58.1 % | `dht20: ok` |
| `light_raw` / `light_lux_est` | 3555 – 3580 / ~873 lux | `ldr: ok` |
| `motion` | `true` throughout | `pir: ok` |

Temperature and humidity drift by hundredths between consecutive samples and
light by a few counts, which is sensor noise -- the signature of a real ADC
rather than a constant.

**The PIR needed a test, not an assumption.** `motion` was `true` in every
sample, which is equally consistent with "someone is sitting next to it" and
with "the pin is floating and an unconnected ESP32 input reads high". The
firmware configured the pin as bare `INPUT`, so both were live hypotheses.
Switching it to `INPUT_PULLDOWN` separates them: an unconnected pin is then
held low, while a PIR's push-pull output overrides the ~45 kΩ pull-down
easily. After reflashing, `motion` stayed `true` from the first sample of a
fresh boot (`seq=12`). Something is actively driving the pin, so **D3 / GPIO6
is the right pin and the PIR is genuinely asserting**. The pull-down is kept:
it turns a disconnected sensor into `false` instead of a permanent false
positive, and stops the RISING interrupt firing on noise.

**One LDR dropout in a 6.5-minute run.** At `seq=78` the health flag went to
`ldr: fault` for a single sample and returned to `ok`, with `light_raw` either
side of it steady around 3590. The flag fires only when the ADC median pins to
a rail (`<= 1` or `>= 4094`), and it is a median of several samples, so a lone
noise spike should not reach it -- a momentary open circuit will. The most
likely cause is a Grove connector not fully seated. Worth reseating before a
long run, and worth watching: if it recurs at a steady rate it is the divider,
not the connector.

*Closed, 2026-11-24:* `motion` does return to `false`. The question was
whether a configured-correctly PIR releases at all or sits latched high; over a
long run the key has been observed both true and false, and a CoreIOT alarm
keyed on `motion == true` both raised and cleared itself. So the ISR, the 5 s
hold and the release all work.

### Bugs that only real hardware found

The automated tests did not catch any of these, because every one needs a device that
is not the simulator.

| # | Bug | Consequence |
|---|---|---|
| 1 | Firmware sent `telemetry.v1`; contracts declare `homepilot.telemetry.v1` | **Every** message from real hardware rejected as malformed, with only a debug warning |
| 2 | `buildStatus` sent `uptime_s`, which `StatusMessage` does not declare, and omitted `mode` | Status rejected under `extra="forbid"`; a real device that got through would have been filed as a simulated one |
| 3 | `ts` was `millis()` since boot, forwarded verbatim to CoreIOT | Telemetry stored at **1970-01-01**. The platform's "latest value" never moved and every dashboard widget was blank -- while the data was arriving correctly the whole time |
| 4 | PIR pin configured as floating `INPUT` | A disconnected sensor reports motion forever |
| 5 | Two gateway processes shared one MQTT client id | A client id names a *session*, not a device: the second connection evicted the first, firing its Last Will, and the two then evicted each other in a loop. The only visible symptom was remote — dashboard RPC timing out |
| 6 | A dashboard cloned from another device carried that device's `deviceId` inside each switch widget's `config.targetDevice` | Both switches issued RPC at an inactive device and timed out, while telemetry on the same dashboard kept updating — so the dashboard looked half-alive |
| 7 | `pwmAttach()`'s return value was ignored | LEDC can refuse a pin. The firmware would have reported `speed_controllable: true` and a duty cycle for a pin it was not driving — a plausible-looking lie about hardware |
| 8 | The registry's offline sweep judged a controller by its silence | A controller publishes on connect and then only when commanded, so a healthy, MQTT-connected board was marked offline 90 s after the last command while it was still answering HTTP and acking commands. Silence is only evidence for a device that would otherwise be talking |
| 9 | The anomaly verdict (T09) went to CoreIOT as a telemetry message of its own, without `temperature_c` | The live RuleChain's filter read the missing key as "not hot": it cleared `High temperature` and sent `setFanState false`, and the next sample raised the alarm and sent `true` again. The controller received same-millisecond on/off pairs from CoreIOT and a WEB notification went out per sample. Unit tests with a fake sink passed; only the real chain showed it. Fixed by sending readings and verdict as one point; `tests/test_anomaly_upstream.py` pins one message per sample, each with the readings |
| 10 | A stale gateway process from an earlier session was still running with the same CoreIOT device token | The platform evidently keeps one session per device token: the two bridges evicted each other every ~2 s (`connected` / `disconnected -- will retry` in a loop). Unique MQTT client ids (bug 5) did not prevent it, so the session is keyed on the token, not only the client id. Only one gateway per token may run |

Bug 3 is the instructive one. `telemetry_sent` was climbing, the connection
was healthy and `last_error` was `null`, so every indicator the gateway
exposes said it was working. It was found by asking CoreIOT for the 1970
window directly:

```
GET /api/plugins/telemetry/DEVICE/<id>/values/timeseries?startTs=0&endTs=600000
  temperature_c  ts=596545  26.65
  humidity_pct   ts=596545  54.94
  light_raw      ts=596545  3596
```

Those are the real board's values -- 26.6 °C and light 3596, not the
simulator's 25.8 °C and 498 -- timestamped nine minutes after the Unix epoch.

A regression test now reads the firmware header and compares each schema
constant against the model default, so bug 1 cannot come back silently.

---

## Measured: live CoreIOT

Date: 2026-11-24. Target: `app.coreiot.io`, real tenant, real device access
token. This is the first time the project has reached the hosted platform; the
docs previously said it never had, and that was accurate until now.

**HTTPS device API**

| Request | Status |
|---|---|
| `POST /api/v1/<token>/telemetry` | 200 |
| `POST /api/v1/<token>/attributes` | 200 |

A second, earlier token returned **401** on both. A device token is per-device
and revocable, so a stale one fails closed rather than silently dropping data.

**MQTT, probed directly** (token as username, no password, port 1883):

```
CONNACK                                   Success
PUBACK  v1/devices/me/telemetry           3
PUBACK  v1/devices/me/attributes          4
PUBACK  v1/devices/me/attributes/request  5
RX      v1/devices/me/attributes/response/1   {}
```

The last line is the one that matters: an inbound frame on a subscribed topic
proves the session is **two-way**. Upload alone would not have shown it.

**The project's own bridge**, gateway container with `COREIOT_ENABLED=true`
plus the simulator publishing to MQTT:

| Elapsed | `connected` | `telemetry_sent` | `rpc_received` | `last_error` |
|---|---|---|---|---|
| 20 s | true | 8 | 0 | null |
| 40 s | true | 12 | 0 | null |
| 60 s | true | 16 | 0 | null |
| 80 s | true | 21 | 0 | null |

Roughly one forwarded telemetry frame every 4 s, matching the simulator's
publish rate — so the bridge is relaying the MQTT contract, not inventing
traffic of its own. No reconnects, no errors.

**What this does not cover.** `rpc_received: 0`: nothing on the platform has
called down into the gateway. The transport is proven in both directions and
the method table is tested against a local broker, but the two have not been
joined up end to end. Doing so needs a dashboard widget or RuleChain, which
needs tenant login.

---

## Reproducing

```bash
pip install -e ".[dev]"
pytest -q                      # all 331 (330 pass, 1 skipped)
pytest -q tests/test_e2e.py -s # the end-to-end flow, with its printout
pytest -q tests/test_ml.py -s  # the measured anomaly numbers

cd firmware/sensor_node && pio run -e yolo_uno_s3
```
