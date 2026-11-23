# CoreIOT setup

CoreIOT (`app.coreiot.io`) is ThingsBoard-compatible, so the gateway speaks the
ThingsBoard **device API** and appears on the platform as a single device.

> ## Verification status — read this first
>
> **This integration has never connected to a live CoreIOT tenant.** It was
> written against the documented ThingsBoard device API and is tested against a
> local broker (50 tests in `tests/test_coreiot.py`), which proves the payload
> shapes, the RPC method table and the round-trip behaviour — but *not* that
> the hosted platform accepts them.
>
> The gateway reports this itself rather than implying success:
>
> ```bash
> curl localhost:8000/api/coreiot/status
> ```
> ```json
> {
>   "configured": false,
>   "connected": false,
>   "verified_against_live_platform": false,
>   "note": "No successful CoreIOT connection yet; see docs/COREIOT_SETUP.md"
> }
> ```
>
> `verified_against_live_platform` flips to `true` only after a real connection
> succeeds. Until then, treat everything below as a procedure to follow, not a
> result to report.
>
> **Dashboard and RuleChain JSON are deliberately not included.** Importable
> dashboard and rule-chain formats are version-specific, and inventing one that
> looks plausible but does not import would waste more time than it saves. The
> widget configuration below is described in terms of what to click, which is
> stable across versions.

---

## 1. Create the device

1. Sign in to `app.coreiot.io`.
2. **Devices → + → Add new device.**
3. Name it, e.g. `homepilot-gateway`.
4. Open the device → **Credentials** → copy the **access token**.

The gateway connects as *one* device representing the whole house. Modelling
each ESP32 as a separate CoreIOT device is possible but means one MQTT
connection per node from the gateway; this is simpler and matches how the
telemetry is already aggregated.

---

## 2. Configure the gateway

In `.env` — **never in source, and never committed**:

```bash
COREIOT_ENABLED=true
COREIOT_HOST=app.coreiot.io
COREIOT_PORT=1883
COREIOT_ACCESS_TOKEN=<the token you copied>
COREIOT_DEVICE_NAME=homepilot-gateway
```

Restart the gateway and check:

```bash
curl -s localhost:8000/api/coreiot/status | python3 -m json.tool
```

`connected: true` and `verified_against_live_platform: true` mean it worked.
If not, `last_error` carries the reason.

### Authentication note

On ThingsBoard the access token is the MQTT **username**, with no password.
A wrong token produces a connection refused with `Not authorized`, which the
client surfaces in `last_error` rather than retrying silently forever.

---

## 3. Topics used

| Direction | Topic |
|---|---|
| Gateway → CoreIOT | `v1/devices/me/telemetry` |
| Gateway → CoreIOT | `v1/devices/me/attributes` |
| CoreIOT → Gateway | `v1/devices/me/rpc/request/+` |
| Gateway → CoreIOT | `v1/devices/me/rpc/response/<id>` |

Telemetry is sent as a flat object of scalars:

```json
{ "temperature_c": 27.9, "humidity_pct": 68.4, "light_raw": 812, "motion": false }
```

Flat and scalar because ThingsBoard stores one row per key — a nested object
would be rejected or stored as an opaque string. Missing metrics are **omitted
rather than sent as null**, so a half-broken sensor does not overwrite good
history with blanks.

---

## 4. RPC methods

CoreIOT is a remote system, so a method name arriving from it is untrusted
input. It **selects from a closed table**; it never names an action directly.
An unknown method is refused, and the refusal lists what is supported.

| Method | Params | Effect |
|---|---|---|
| `setLightState` / `setLedState` | boolean-ish | Light on/off |
| `setFanState` | boolean-ish | Fan on/off |
| `setLightColor` | `{"color": "..."}` | Colour by name or hex |
| `setValue` | `{"target": "fan"\|"light", "value": true}` | Switch-widget form |
| `getValue` / `getDeviceState` | — | Current light/fan/online state |
| `getTelemetry` | — | Latest readings |
| `listAutomations` | — | Automation rules |

Two details worth knowing before you wire a widget:

* **`setValue` without a `target` is refused, not guessed.** A ThingsBoard
  switch widget sends a bare boolean, and with two actuators there is no way to
  tell which one it means. The error tells you to add
  `"target": "fan"` or `"target": "light"` to the widget's RPC params.
* **Boolean coercion is generous**, because widgets send several shapes: a bare
  `true`, a number, the strings `"true"/"on"/"1"/"yes"`, or an object with
  `value` / `state` / `enabled` / `on`.

Every RPC-issued command is recorded with `issued_by: "coreiot"`, so the audit
log distinguishes it from a dashboard click or an LLM action.

### Trying the methods without a tenant

```bash
curl -s -X POST localhost:8000/api/coreiot/rpc/simulate \
  -H 'Content-Type: application/json' \
  -d '{"method":"setLightState","params":true}' | python3 -m json.tool
```

This runs the exact dispatch path the platform would, locally. It is how the
method table was tested, and it is the fastest way to check a widget's params
before wiring it up.

---

## 5. Dashboard widgets

On the device's **Latest telemetry** tab the keys above appear once telemetry
flows. From there:

**Readings** — add a *Charts → Time series* widget and select
`temperature_c` and `humidity_pct`.

**Light switch** — add a *Control → Switch* widget, set its RPC method to
`setLightState`. Leave the params as the widget's own boolean.

**Fan switch** — a second *Switch* widget with method `setFanState`.

If you prefer one generic widget, use `setValue` and set the RPC params to
`{"target": "fan", "value": true}` — remembering that a bare boolean is
refused on purpose.

**State readback** — a widget that needs an initial value calls `getValue`,
which returns `{"success": true, "light": {...}, "fan": {...}, "online": ...}`.

---

## 6. If it does not connect

| Symptom | Likely cause |
|---|---|
| `Not authorized` in `last_error` | Wrong access token, or it was regenerated |
| Connection times out | Port 1883 blocked outbound; try from the same host with `mosquitto_pub -h app.coreiot.io -u <token> -t v1/devices/me/telemetry -m '{"x":1}'` |
| Connected, no data on the platform | Telemetry only flows when a device is publishing — check `/api/devices` shows one online first |
| RPC does nothing | Check the method name against §4; `/api/coreiot/rpc/simulate` will tell you if it is in the table |

---

## 7. Security

* The access token is a credential. It lives in `.env`, which is gitignored,
  and is passed to the container through compose's environment. It is never
  hardcoded and never committed.
* The gateway sends telemetry and device state. It does not forward chat
  transcripts, audio, or anything from the LLM.
* A token can be regenerated in the device's **Credentials** tab if exposed.
