# CoreIOT setup

CoreIOT (`app.coreiot.io`) is ThingsBoard-compatible, so the gateway speaks the
ThingsBoard **device API** and appears on the platform as a single device.

> ## Verification status — read this first
>
> **The gateway has reached a live CoreIOT tenant.** Measured 2026-11-24
> against `app.coreiot.io` with a real device access token:
>
> | Check | Result |
> |---|---|
> | `POST /api/v1/<token>/telemetry` (HTTPS) | **200** |
> | `POST /api/v1/<token>/attributes` (HTTPS) | **200** |
> | MQTT CONNACK on `app.coreiot.io:1883` | **Success** |
> | QoS-1 PUBACK for telemetry / attributes | **received** (3 of 3) |
> | `v1/devices/me/attributes/response/1` inbound frame | **received** — traffic is two-way, not upload-only |
> | Gateway bridge `connected` | **true** |
> | Gateway `telemetry_sent` over 80 s | **8 → 12 → 16 → 21**, `last_error: null` |
>
> ```json
> {
>   "configured": true,
>   "connected": true,
>   "verified_against_live_platform": true,
>   "host": "app.coreiot.io",
>   "port": 1883,
>   "telemetry_sent": 21,
>   "rpc_received": 0,
>   "last_error": null
> }
> ```
>
> `verified_against_live_platform` is not a constant — it is
> `self._ever_connected` (`gateway/homepilot_gateway/coreiot/client.py:90`), so
> it can only be `true` because a real broker accepted the connection.
>
> **Platform-to-gateway RPC also works.** Three calls issued from the tenant
> reached `CoreIotBridge` and `rpc_received` went 0 → 3:
>
> | Call | Result |
> |---|---|
> | `getValue` | `success: true`, returned the real device's light/fan state |
> | `rebootEverything` | refused: `unsupported RPC method`, with the supported list — the closed method table holds against the live platform |
> | `setLightState` | reached the gateway, then `timeout: no acknowledgement from esp32-controller-01 within 6.0s` |
>
> That last line is the honest state of things: the command path is proven as
> far as the gateway, and no further, because no controller node is wired yet.
> Nothing physical has been switched on by CoreIOT.
>
> One device token is **not** tenant access. It can publish telemetry and
> attributes for its own device and nothing else; it cannot read the tenant,
> create dashboards, or call RPC — those need a tenant login.
>
> **On dashboard JSON.** Importable dashboard formats are version-specific, so
> this repository still ships none — inventing one that looks plausible and
> does not import would waste more time than it saves.
>
> The dashboard that now exists in the tenant was not invented either. It was
> built by reading an existing dashboard out of the same tenant
> (`GET /api/tenant/dashboards`, then `GET /api/dashboard/{id}`), taking the
> widget objects from it as templates, and retargeting them at the HomePilot
> device. That way every field came from a dashboard this CoreIOT version had
> already accepted. The widget types it uses, should you want to rebuild it by
> hand:
>
> | Widget | `typeFullFqn` | Bound to |
> |---|---|---|
> | Value cards (×4) | `system.cards.value_card` | `temperature_c`, `humidity_pct`, `light_lux_est`, `motion` |
> | Chart | `system.time_series_chart` | `temperature_c` + `humidity_pct` |
> | Switches (×2) | `system.single_switch` | RPC `setLightState`, `setFanState` |
>
> For a switch, the method name lives at
> `config.settings.onUpdateState.executeRpc.method` (and the matching
> `offUpdateState`). Point it at a method `CoreIotBridge` actually supports —
> the bridge refuses anything else by design.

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

`connected: true` and `verified_against_live_platform: true` mean it worked;
that is the state measured above. If not, `last_error` carries the reason.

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

## A dashboard switch that fails with "Request timeout"

The RPC never reached this gateway. Check the gateway first, because its
own counter settles the question without touching the platform:

```bash
curl -s localhost:8001/api/coreiot/status
# {"connected": true, "telemetry_sent": 32, "rpc_received": 0, ...}
```

`connected: true` with telemetry climbing and `rpc_received` stuck at 0
means the bridge is healthy and the request died on the CoreIOT side. Two
causes seen on this project, in order of likelihood:

1. **The widget targets a different device.** A switch widget stores a
   device id, not an alias, in `config.targetDevice.deviceId`. Cloning a
   dashboard copies the *source* dashboard's device id, so the switches
   point at whatever device that dashboard used -- here an old, inactive
   lab device -- and the RPC waits for a session that will never answer.
   Compare it with the device whose access token is in `COREIOT_ACCESS_TOKEN`:

   ```
   GET /api/tenant/devices?pageSize=50&page=0        -> device ids and names
   GET /api/device/{id}/credentials                  -> which token is whose
   GET /api/plugins/telemetry/DEVICE/{id}/values/attributes/SERVER_SCOPE
                                                     -> active true/false
   ```

   A device showing `active=false` while the gateway reports itself
   connected is the giveaway: the switch is talking to the wrong one.

2. **Two gateways sharing one access token.** Both present the same MQTT
   client id, so each eviction kills the other's session and the RPC is
   routed to whichever one just died. `connected: false` with
   `last_error: null` is what a kicked session looks like. Per-process
   session ids stop this silently corrupting the picture, but running two
   gateways against one device token is still a misconfiguration.

Once the target is right, the whole path can be checked without touching
the dashboard, as a tenant:

```
POST /api/rpc/twoway/{deviceId}   {"method": "setFanState", "params": true}
-> 200 in 2.6s
   {"success":true,"acknowledged":true,"status":"applied","command_id":"..."}
```

That response is the full round trip: CoreIOT to the gateway over MQTT, on
to the node, and the node's ack back. `acknowledged: true` means a device
answered -- it does not mean a fan turned. Only eyes on the bench show that.
