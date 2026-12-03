# MQTT contract

The single interface between devices and the gateway. Firmware, the virtual
ESP32 simulator and the gateway all speak exactly this — which is what makes
`MOCK_MODE` a swap of the *device* rather than of the backend.

Authoritative definitions live in two places that must stay in step:

| Side | File |
|---|---|
| Python (gateway, simulator, tests) | `contracts/homepilot_contracts/models.py`, `topics.py` |
| C++ (ESP32 firmware) | `firmware/shared/homepilot_protocol.h`, `homepilot_messages.h` |

Every JSON example below was generated from the Pydantic models, not written
by hand, so it is what actually goes on the wire.

---

## 1. Topics

`ROOT = homepilot`. Every channel has two addressing forms, and devices
subscribe to both:

| Purpose | Broadcast (flat) | Targeted |
|---|---|---|
| Telemetry (device → gateway) | `homepilot/sensors/telemetry` | `homepilot/sensors/<device_id>/telemetry` |
| Command (gateway → device) | `homepilot/devices/command` | `homepilot/devices/<device_id>/command` |
| State (device → gateway) | `homepilot/devices/state` | `homepilot/devices/<device_id>/state` |
| Ack (device → gateway) | `homepilot/devices/ack` | `homepilot/devices/<device_id>/ack` |
| Status / LWT (device → gateway) | `homepilot/devices/status` | `homepilot/devices/<device_id>/status` |

Gateway-originated side channels:

| Topic | Meaning |
|---|---|
| `homepilot/gateway/status` | Gateway online/offline, retained, also its Last Will |
| `homepilot/gateway/event` | Automation fired, command timed out, and similar |
| `homepilot/gateway/anomaly` | An anomaly the detector raised |

The gateway subscribes to eight filters at QoS 1 (`GATEWAY_SUBSCRIPTIONS`):
the five flat topics above that flow inbound, plus the `+` wildcard form of
telemetry, state, ack and status.

Why both forms exist: the gateway publishes a **targeted** command when it
knows the device id and falls back to the broadcast topic otherwise, so a
single-controller setup works before the gateway has heard from anything,
while a multi-device setup never actuates the wrong node.

### QoS and retain

* **QoS 1 everywhere.** Commands and acks must not be lost; duplicates are
  handled by `command_id` de-duplication (§4) rather than by QoS 2, which
  costs two extra round trips on a constrained device for no benefit here.
* **`state` and `status` are retained.** A dashboard or gateway that connects
  late learns the current world immediately instead of waiting up to a full
  telemetry period looking at empty cards. `should_retain(topic)` decides this
  from the topic suffix, so firmware and gateway cannot disagree.
* **Telemetry, acks and events are not retained.** They describe a moment, and
  a retained one would be replayed as though it had just happened.

### Last Will and Testament

Every device registers, *before* connecting, a will on its own
`homepilot/devices/<id>/status` topic carrying `online: false`, retained. A
node that loses power or Wi-Fi is therefore marked offline by the broker
within the keepalive window, with no polling. The gateway does the same on
`homepilot/gateway/status`.

**Silence is not evidence for every device.** The gateway also sweeps devices
that have gone quiet for longer than `device_offline_after_s` (90 s), for the
case where a node vanishes so abruptly that the LWT never fires. That sweep
applies only to devices that publish *unasked*. A sensor node publishes every
few seconds, so its silence means something. A controller node publishes on
connect and then only when it is commanded, so its silence means nothing — and
sweeping it marked a healthy, MQTT-connected board offline a few minutes after
the last command, while it was still answering HTTP and acking commands.

A controller's liveness is therefore the retained status, the Last Will, and
one more signal: **a command that goes unanswered**. Being asked directly and
saying nothing is evidence in a way that silence alone is not, and it needs no
timer and no heartbeat traffic. Any ack, status or telemetry puts the device
back online.

---

## 2. Envelope

Every payload is a small fixed header plus typed content:

| Field | Type | Meaning |
|---|---|---|
| `schema` | string | `homepilot.<kind>.v1`. A consumer rejects what it does not know. |
| `msg_id` | hex string | Unique per message; makes a log traceable. |
| `device_id` | string | Who sent it. |
| `ts` | int | Epoch **milliseconds**, UTC. The contract's only time unit. |
| `seq` | int | Monotonic per device; makes reordering and gaps visible. |

`extra="forbid"` on every model: an unknown field is an error, not something
silently dropped. That turns a firmware/gateway mismatch into a loud failure
during development instead of a silent one in the field.

### Schema registry

```
homepilot.telemetry.v1       -> TelemetryMessage
homepilot.command.v1         -> CommandMessage
homepilot.ack.v1             -> AckMessage
homepilot.state.v1           -> DeviceStateMessage
homepilot.status.v1          -> StatusMessage
homepilot.anomaly.v1         -> AnomalyEvent
```

---

## 3. Messages

### 3.1 Telemetry — `homepilot/sensors/<id>/telemetry`

```json
{
  "schema": "homepilot.telemetry.v1",
  "msg_id": "e966dc3a1e6f4f75800793cbe9887efd",
  "device_id": "esp32-sensor-01",
  "ts": 1795465868563,
  "seq": 142,
  "role": "sensor_node",
  "mode": "real",
  "readings": {
    "temperature_c": 27.9,
    "humidity_pct": 68.4,
    "light_raw": 812,
    "light_lux_est": 64.3,
    "motion": false
  },
  "health": {}
}
```

Every field inside `readings` is optional, and at least one must be present. A
node whose DHT20 has failed still reports light and motion rather than
dropping the whole sample — but it **omits** temperature and humidity rather
than sending the last good value. Repeating a stale reading would defeat the
stuck-sensor detection that exists precisely to catch that failure.

`health` maps a sensor name to `ok` / `stale` / `fault` / `absent`.

Ranges are enforced by the contract, not merely documented:
`temperature_c` −40…125, `humidity_pct` 0…100, `light_raw` 0…65535.

### 3.2 Command — `homepilot/devices/<id>/command`

```json
{
  "schema": "homepilot.command.v1",
  "msg_id": "5e6b94a9948940f0880f60ff67249b80",
  "device_id": "esp32-controller-01",
  "ts": 1795465868563,
  "seq": 0,
  "command_id": "6d2dd5a222854544b12ad9a745d2fd7a",
  "action": "set_light",
  "params": { "state": "on", "color": { "r": 0, "g": 0, "b": 255 }, "brightness": 80 },
  "issued_by": "llm",
  "expires_at": 1795465878563
}
```

| Action | Params model | Fields |
|---|---|---|
| `set_light` | `SetLightParams` | `state`, `color` (RGB), `brightness` 0–100 |
| `set_fan` | `SetFanParams` | `state`, `speed` 0–100 |
| `set_lcd` | `SetLcdParams` | `line1`, `line2` (≤16 chars each) |
| `request_state` | — | none |
| `identify` | — | none |
| `reboot` | — | none |

`issued_by` is one of `user`, `llm`, `automation`, `coreiot`, `system`,
`test`. It is carried all the way into the audit log, so "who turned the fan
on at 3am" is answerable.

`expires_at` is the point after which the device must **discard** the command
rather than apply it. This matters on reconnect: a QoS 1 command queued while
a node was offline would otherwise be delivered minutes later and switch a
light on in an empty room. The device compares against its own clock, so the
check is coarse but monotonic.

### 3.3 Ack — `homepilot/devices/<id>/ack`

```json
{
  "schema": "homepilot.ack.v1",
  "msg_id": "f80ff76c9e8249c1a885b467eae30660",
  "device_id": "esp32-controller-01",
  "ts": 1795465868563,
  "seq": 0,
  "command_id": "6d2dd5a222854544b12ad9a745d2fd7a",
  "status": "applied",
  "action": "set_light"
}
```

`status` is one of:

| Status | Meaning |
|---|---|
| `accepted` | Understood, not yet applied |
| `applied` | Hardware actually changed |
| `rejected` | Refused — bad parameters, or expired |
| `duplicate` | This `command_id` was already handled |
| `error` | Attempted and failed, e.g. `set_lcd` with no display attached |

The device publishes the **ack first, then the new state**. A dashboard
therefore never sees a state change it cannot attribute to a command.

### 3.4 State — `homepilot/devices/<id>/state` (retained)

```json
{
  "schema": "homepilot.state.v1",
  "msg_id": "e502b84bac564fa0ae064c78ee74a498",
  "device_id": "esp32-controller-01",
  "ts": 1795465868563,
  "seq": 0,
  "role": "controller_node",
  "mode": "real",
  "light": { "state": "on", "color": { "r": 0, "g": 0, "b": 255 }, "brightness": 80 },
  "fan": { "state": "off", "speed": 0 },
  "lcd": { "line1": "", "line2": "" },
  "firmware": "0.0.0"
}
```

This is the device reporting what its hardware is *actually doing* — not an
echo of the command. The gateway's registry is updated only from this message,
which is the mechanism behind the system's central promise: **the dashboard
cannot show a light as on unless a device said it was.**

### 3.5 Status — `homepilot/devices/<id>/status` (retained, and the Last Will)

```json
{
  "schema": "homepilot.status.v1",
  "msg_id": "68213e279db64088b4f8b79e5a3e5b4c",
  "device_id": "esp32-controller-01",
  "ts": 1795465868563,
  "seq": 0,
  "online": true,
  "role": "controller_node",
  "mode": "mock",
  "ip": "192.168.1.42",
  "firmware": "1.0.0",
  "rssi": -58,
  "uptime_s": 3600
}
```

The will payload is the same shape with `online: false`.

---

## 4. Command de-duplication

QoS 1 is *at least once*: a command can legitimately arrive twice. Replaying
`set_light` is harmless, but replaying `reboot` is not, and a duplicate ack
would corrupt the gateway's latency measurement.

Both sides keep a bounded FIFO of recently seen `command_id`s:

* **Firmware** — `firmware/shared/homepilot_dedup.h`, `CommandDeduper<32>`,
  fixed-size and allocation-free. A second delivery is acked `duplicate` and
  the hardware is not touched.
* **Gateway** — correlates acks back to the command it sent.

A command arriving with **no** `command_id` is admitted rather than dropped.
That is deliberate: a hand-published `mosquitto_pub` during bring-up should
work, and a missing id cannot collide with anything.

---

## 5. Device identity and the MOCK/REAL boundary

`mode` (`mock` | `real`) is carried on telemetry, state and status so the
gateway and the dashboard can state which world a reading came from. The
virtual device sets `mock`; firmware sets `real`. Nothing else in the backend
branches on it — the simulator and an ESP32 are interchangeable to the gateway,
and swapping them changes no gateway code.

---

## 6. Checking the contract by hand

With the stack up (`docker compose up -d mosquitto`, or
`python scripts/dev_broker.py` if mosquitto is unavailable):

```bash
mosquitto_sub -h localhost -t 'homepilot/#' -v
```

```bash
mosquitto_pub -h localhost -t 'homepilot/devices/esp32-controller-01/command' -q 1 -m '{"schema":"homepilot.command.v1","msg_id":"manual01","device_id":"esp32-controller-01","ts":0,"seq":0,"command_id":"manual01","action":"set_light","params":{"state":"on","color":{"r":255,"g":0,"b":0}},"issued_by":"test"}'
```

A conforming device answers on `.../ack` then `.../state`.

To clear a retained topic left behind by a device that is gone, publish an
empty retained payload to it:

```bash
mosquitto_pub -h localhost -t 'homepilot/devices/esp32-controller-01/state' -r -n
```
