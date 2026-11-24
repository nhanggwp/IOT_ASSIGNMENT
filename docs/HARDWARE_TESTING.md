# Hardware bring-up and testing

A step-by-step procedure for tomorrow, when the boards arrive. Each step has
an expected result and a "if it fails" branch, so a problem is isolated to one
peripheral rather than to "the firmware".

> **Status, stated plainly: none of this has been run.** No ESP32, DHT20, LDR,
> PIR, LCD, RGB LED or fan has been connected to anything at the time of
> writing. What *has* been verified is that the firmware compiles for eight
> board/peripheral combinations and that its compile-time pin guards fire. Any
> claim beyond that would be invented.

Work through this in order. Do not wire everything and flash once.

---

## 0. Before power

- [ ] Read `docs/HARDWARE_WIRING.md`, including the motor-safety section.
- [ ] Identify the board from its silkscreen (YoloUNO S3 / generic S3 / classic).
- [ ] Check every pin in `firmware/shared/homepilot_board.h` against the board.
- [ ] Correct them, preferably via `build_flags` in `platformio.ini`.
- [ ] Copy `secrets_example.h` to `secrets.h` in **both** node directories and
      fill in Wi-Fi and MQTT details. `secrets.h` is gitignored; keep it that way.

```bash
cd firmware/sensor_node     && cp src/secrets_example.h src/secrets.h
cd firmware/controller_node && cp src/secrets_example.h src/secrets.h
```

---

## 1. Bare board

Flash with **nothing wired** except USB.

```bash
cd firmware/sensor_node
pio run -e yolo_uno_s3 -t upload
pio device monitor -b 115200
```

**Expect** a banner naming the firmware version, the device id, `HP_BOARD`,
and the pin map, followed by the line:

```
VERIFY THESE PINS against your board before trusting any reading.
```

then Wi-Fi association and an MQTT connection.

*No serial output at all* → wrong upload port, wrong baud, or (on an S3) the
USB-CDC flag missing. The S3 environments set
`-D ARDUINO_USB_CDC_ON_BOOT=1`; without it the console is on UART0, not USB.

*Boot loop* → almost always power. Try a different cable and a powered hub
before suspecting the firmware.

*Wi-Fi never associates* → ESP32 radios are 2.4 GHz only. A 5 GHz-only SSID
will never appear.

---

## 2. I²C scan

Wire the DHT20 (and the LCD if you have it) to SDA/SCL, 3V3 and GND. Nothing
else.

The sensor node logs at boot whether the DHT20 answered:

```
[dht20] not ready at boot: <reason>
```

Absence of that line means it answered.

**Expect** `0x38` for the DHT20, and `0x27` or `0x3F` for the LCD backpack.

*Nothing on the bus* → SDA and SCL swapped; or missing pull-ups (4.7 kΩ to
3V3 on each line) if your breakout does not include them; or the pins are not
the ones you think they are.

---

## 3. DHT20

**Expect** telemetry lines:

```
[mqtt] telemetry seq=1 t=27.31 h=68.40 light=812 motion=0
```

Temperature and humidity should match the room to within a degree or two.

*`read failed` repeatedly* → the driver verifies a CRC-8 (polynomial `0x31`,
init `0xFF`) and rejects an all-zero frame. Both usually mean a marginal
connection or a bus shared with something that is holding a line.

*Values frozen at exactly the same reading* → the driver **never** substitutes
the last good value on failure, by design. A frozen value therefore means the
sensor really is returning it, and the gateway's stuck-sensor detection should
flag it within a few samples. That is a good opportunity to confirm the
anomaly path works on real hardware.

---

## 4. LDR

**Expect** `light=` to change as you cover the sensor and shine a light on it.

*Always 0 on an ESP32-S3* → the classic symptom of an ADC2 pin. It must be
GPIO 1–10. The firmware asserts this, so if it compiled, the pin is on ADC1
and the fault is wiring.

*Always at maximum* → divider resistor missing, or the LDR is wired to GND
rather than 3V3.

---

## 5. PIR

**Expect** `motion=1` when you move, returning to `0` after the hold expires.
The firmware adds a 5 s hold of its own, so set the module's own hold
potentiometer to minimum or the two will compound.

*Permanently 1* → most HC-SR501 modules need 30–60 s to settle after power-up.
Wait before concluding anything. If it persists, check the output is not 5 V
logic.

---

## 6. LCD

**Expect** text on the display after the controller boots.

*Backlight on, no characters* → contrast. Turn the potentiometer on the
backpack.

*Nothing at all* → the driver probes `0x27` then `0x3F` and sets itself
unavailable if neither answers. It will not block the DHT20, so the node keeps
working; the LCD is simply absent, and a `set_lcd` command is acked
**`error`**, not `applied`. That is the honest answer and the dashboard shows
it.

---

## 7. RGB LED

```bash
curl "http://<controller-ip>/light?state=on&r=255&g=0&b=0"
curl "http://<controller-ip>/light?state=on&r=0&g=255&b=0"
curl "http://<controller-ip>/light?state=on&r=0&g=0&b=255"
```

The controller serves a small HTTP interface so a browser can drive it with no
tooling and no gateway.

*Colours wrong* → R/G/B pins swapped. Fix in `build_flags`.

*Very dim* → series resistors too large, or a common-anode LED wired as
common-cathode (which inverts the duty cycle).

---

## 8. Fan — last, and carefully

Re-read the motor-safety section first. Then:

1. Driver **unpowered**, fan disconnected. Issue a fan command and confirm with
   a meter that the PWM pin moves.
2. Power the driver from its own supply, fan still disconnected. Confirm the
   driver's output switches.
3. Connect the fan.

```bash
curl "http://<controller-ip>/fan?state=on&speed=60"
curl "http://<controller-ip>/fan?state=off"
```

*The ESP32 resets when the fan starts* → supply sag. Separate the rails and
add a 100 µF capacitor across the driver's input.

*Fan runs at full speed only* → the driver does not accept PWM. Build with
`-D HP_FAN_HAS_SPEED_CONTROL=0` so the firmware reports on/off honestly rather
than claiming a speed it cannot produce.

---

## 9. Built-in self-test

```bash
curl http://<controller-ip>/selftest
```

Checks the LCD bus, Wi-Fi, MQTT and whether an ESP-NOW peer has been heard in
the last 15 s; then **cycles the RGB LED red → green → blue** and **pulses the
fan at 60 % for 800 ms**, restoring the previous state afterwards.

Those last two are reported as `ok: true` with the detail "confirm by eye" and
"confirm by ear", because the firmware has no way to know whether the LED lit.
It is telling you it drove the output, not that the output worked.

---

## 10. End to end, on real hardware

With both nodes running and `MOCK_MODE=false`:

```bash
mosquitto_sub -h <broker> -t 'homepilot/#' -v
```

- [ ] Sensor node telemetry arrives on `homepilot/sensors/<id>/telemetry`.
- [ ] Both nodes publish a retained `status` with `online: true`.
- [ ] The dashboard header reads **REAL**, not MOCK.
- [ ] A dashboard light command produces an `ack` then a `state`, and the tile
      moves only after the state arrives.
- [ ] **Pull power from the controller.** Within the keepalive window the
      broker publishes its Last Will and the dashboard marks it offline.
- [ ] Restore power; the retained state replays and the dashboard recovers.
- [ ] Say "bật đèn màu xanh" into the dashboard microphone; the transcript
      appears for review; sending it lights the real LED blue.
- [ ] Unplug the DHT20 mid-run; telemetry continues without temperature and
      humidity rather than stopping or repeating the last value.

---

## 10a. ESP-NOW link and local rules (T06)

The two nodes talk to each other directly, with no broker in the path. The
sensor sends a `SensorFrame` every 2 s and **at once** when motion starts; the
controller evaluates four local rules and answers each frame with a
`StateFrame` (wire format: `firmware/shared/homepilot_espnow.h`).

| Rule | Condition | Action | Only if |
|---|---|---|---|
| R1 | motion **and** `light_raw < 500` | light on | no person holds the light |
| R2 | no motion for 60 s | light off | R1 **or an automation** turned it on |
| R3 | temperature `> 30 °C` | fan on | no person holds the fan |
| R4 | temperature `< 28 °C` | fan off | R3 **or an automation** turned it on |

Thresholds match the CoreIOT RuleChain and are build flags
(`HP_RULE_DARK_RAW`, `HP_RULE_HOT_C`, `HP_RULE_COOL_C`, `HP_RULE_LIGHT_IDLE_MS`,
`HP_RULE_MANUAL_HOLD_MS`). `HP_LOCAL_RULES_MODE=1` restores the old behaviour
of running the rules only while MQTT is down.

Who moved an actuator last decides what the rules may do, read from the
command's `issued_by`:

| Command from | `/status` owner | Rules |
|---|---|---|
| a person: dashboard / voice (`user`), assistant (`llm`), this node's `/light` `/fan` | `remote` / `http` | **hands off for 5 min** |
| an automation: gateway rules (`automation`), CoreIOT RuleChain or switch (`coreiot`) | `automation` | may switch it **off** (R2, R4) |

The second row exists because the RuleChain sends "light on" on every dark,
moving sample and never sends "light off". Held like a person's command, that
kept the light on forever.

Checks, both serial monitors open:

- [x] Controller prints `[espnow] sensor node found at ...`; the sensor prints
      `[espnow] controller found at ... -- now unicast`.
- [x] The sensor prints `[espnow] controller: light=... rule=... rtt=..ms`
      every 2 s. **Record the RTT range for the report.**
- [x] Every 30 s the sensor prints `[espnow] link UP: sent=N replies=M ...`.
      `M / N` is the delivery ratio; record it.
- [ ] Cover the LDR, wave at the PIR: the sensor prints `motion edge -> sent
      seq=.. at once`, the controller prints `[rules] R1 ... -> light ON`, and
      the LED lights. The dashboard tile follows (state is published to MQTT).
- [ ] Stay still for 60 s: `R2 ... -> light OFF`.
- [ ] Warm the DHT20 above 30 °C (a hand around it): `R3 -> fan ON`; let it
      cool below 28 °C: `R4 -> fan OFF`.
- [ ] Turn the light off from the dashboard while waving at the PIR: it
      **stays off** (`light_owner: remote` in `/status`). `GET /rules?release=1`
      hands it back to the rules at once.
- [ ] With CoreIOT connected, let the RuleChain light the LED (`light_owner:
      automation`), then stay still for 60 s: R2 still switches it off.
- [ ] `GET /rules?enabled=0`, wave: nothing happens. `GET /rules?enabled=1`,
      wave: light on. A clean before/after for the demo video.
- [x] **Stop the broker / gateway.** R1–R4 keep working: this is the part that
      shows ESP-NOW is doing the work, not MQTT.
- [x] `GET /status` → `espnow_peer` (frames, MAC, last sample) and
      `local_rules` (last rule, owners, thresholds) for a report screenshot.

### Run on two boards — 2026-12-03

Sensor: Yolo UNO ESP32-S3 (MAC `80:B5:4E:E9:33:40`, `sensor-0.4.0`).
Controller: Yolo:Bit S3 (MAC `D0:CF:13:36:85:A0`, `yolobit_ota_usb`, reports `1.0`).
Both joined the same 2.4 GHz access point (channel 1). Numbers are from a
239 s serial capture of the sensor node.

| Measured | Result |
|---|---|
| Peer discovery | each side learned the other's MAC from the first frame; sensor switched to unicast |
| Delivery | `sent=105 replies=104 send_fail=0 bad=0` — the one missing reply is the frame sent in the same tick as the log line |
| RTT (118 replies logged) | min 3 ms, median 4 ms, p95 9 ms, max 17 ms |
| Broker stopped for 91 s | sensor's MQTT failed 8 times; ESP-NOW kept going: 46 replies, median RTT 4 ms |
| Local rule with no gateway involved | `R3 31.8 C > 30.0 C -> fan ON` fired on the controller within seconds of boot, **before either board had joined Wi-Fi** |
| `/status` | `espnow_peer.frames_rx` = `replies_tx`, `frames_bad: 0`, `replies_failed: 0`, `fan_owner: rule` |

Not yet done on this run: R1/R2 (needs someone to cover the LDR and wave at
the PIR — nobody was at the bench; the LED module is also not plugged in yet)
and R4 (needs the room below 28 °C).

**Fan physically spinning, driven by the local rule.** Later the same session
the fan was seen turning at the bench while `/status` read `fan: on, speed 100,
fan_owner: rule, last_rule: hot_fan_on` with the sensor at 32.02 °C — so the
motor responds, and the rule that switched it on ran over ESP-NOW with no
gateway decision involved. This closes the "fan does not spin" question of §12
for this setup.

ESP-NOW rides on the Wi-Fi radio, so **both nodes must be on the same Wi-Fi
channel** — joining the same access point does that. If one node cannot join
Wi-Fi it scans across channels and the link drops until it does.

---

## 11. Things that will probably go wrong first

Ranked by how often they bite, from the shape of the code rather than from
experience with these specific boards:

1. **A pin that is not what the placeholder says.** This is the single most
   likely failure, and it is why every number is flagged as unverified.
2. **Power.** Brownouts masquerade as firmware bugs.
3. **ADC2 and Wi-Fi.** Silent zeros, no error anywhere.
4. **2.4 GHz vs 5 GHz Wi-Fi.** The SSID simply never appears.
5. **MQTT buffer size.** `-D MQTT_MAX_PACKET_SIZE=1024` is set; a larger
   payload is dropped with `telemetry did not fit its buffer -- not publishing`
   rather than being silently truncated.
6. **The board not actually being a YoloUNO.** Compiles, runs, different chip.

## 12. Yolo:Bit S3 as the separate controller

The sensor node stays on the Yolo UNO. Use the controller's `yolobit_s3`
environment for the Yolo:Bit S3 with 16 MB flash, not `yolo_uno_s3` or the
classic ESP32 environment. The connected board's stock MicroPython runtime
reported `Yolo:Bit with ESP32S3`, with P0 mapped to GPIO1, P14 to GPIO21,
P19 to GPIO12 and P20 to GPIO11.

- Connect the kit's **fan module, including its driver**, to shield port P0.
  Its single SIG input is PWM on GPIO1; it has no direction input.
- The optional external NeoPixel output is reserved on P14 / GPIO21.
  There is no separate status LED output in this profile, so a status blink
  cannot interfere with that data line. External lights still require their
  own physical check before claiming they work.
- The LCD I2C pins remain SDA/GPIO11 and SCL/GPIO12. An absent LCD does not
  prevent fan operation.

Copy `src/secrets_example.h` to `src/secrets.h` in `controller_node` and use
the same Wi-Fi and broker as the working sensor. Keep the controller's
distinct device ID `esp32-controller-01`.

To enter the ROM loader, hold B, tap Reset and then release B. Holding B
while reconnecting USB also works. Use `pio device list` to find the new
USB JTAG/serial port; do not accidentally select the sensor node's port.

Before replacing the original MicroPython image, save the full flash to
`data/hardware-backups/` (gitignored). Then, from `firmware/controller_node`:

```bash
pio run -e yolobit_s3 -t upload --upload-port <controller-port>
pio device monitor --port <controller-port> --baud 115200
```

Confirm the controller appears online in the gateway before testing fan
on/off. A returned ACK confirms that the output was driven; a person still
needs to confirm that the fan physically rotates and stops.

### What happened when we tried it — 2026-11-24

The fan does not rotate. Everything on the software side of the pin checks
out, which is worth writing down because it narrows the problem to the board.

Ask the board rather than the build file. `/status` now reports the pin map it
compiled with, so there is nothing to infer:

```bash
curl -s http://<controller-ip>/status | python3 -m json.tool
# "pins": {"fan_pwm": 1, "ws2812": 21, "i2c_sda": 11, "i2c_scl": 12,
#          "fan_speed_control": true, "fan_pwm_attached": true}
```

`fan_pwm_attached: true` is the useful one: LEDC accepted GPIO1. It can refuse
a pin, and until recently the firmware ignored the return value and would have
cheerfully reported a duty cycle for a pin it was not driving. It is driving
it.

Commands arrive and are acknowledged — from the web UI, from a CoreIOT
dashboard switch and from the CoreIOT rule chain — with `ack_status: applied`
and the board's own boot-relative timestamp in the ack. So the whole path up to
and including "set the pin" is real. What is not real is the airflow.

To rule out a wrong pin entirely, `/pin` drives one GPIO high for a given time
and then releases it:

```bash
curl -s "http://<controller-ip>/pin?gpio=1&ms=1500"
# {"gpio":1,"driven_ms":1500,"released":true}
```

It refuses anything unsafe on this chip — 26–37 (SPI flash and octal PSRAM),
19/20 (USB D-/D+), 0 and 46 (straps) — and the pins already in use. All 25
probeable GPIOs were pulsed in turn, four passes, with the fan pin pulsed
between passes as a marker. Nothing moved the fan, so this is not a
mis-assigned pin.

**The remaining suspect is power, not signal.** The breakout is marked
**VIN +5–9 V**, and a motor driver fed only from USB through the shield has no
rail to switch. Before trying anything else:

1. Put 5–9 V on the board's VIN (its own adapter or battery pack), USB still
   attached for serial.
2. `curl "http://<controller-ip>/pin?gpio=1&ms=2000"` and watch the propeller.
3. If it turns, the firmware was right all along and the fan should now follow
   `set_fan` as well.

If it still does not turn with VIN powered, the next things to check are the
module's own connector seating and whether that port on the shield is live at
all — swap the fan module to another port and re-run `/pin` with that port's
GPIO. Until one of those turns the propeller, the honest claim remains: the
command path works to the board's acknowledgement, and no actuator has been
observed responding.
