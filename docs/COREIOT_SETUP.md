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
> **Update, later the same day.** A controller node is now wired, and the two
> paragraphs above are out of date in the gateway's favour. Commands issued
> from the tenant — a dashboard switch, and the rule chain in section 6 — reach
> the ESP32 and come back acknowledged (`ack_status: applied`), with the
> acknowledgement carrying the controller's own boot-relative timestamp, so a
> real device answered. The fan motor still does not physically spin: the
> controller sets the pin and says so, and the motor rail is the open question
> in [HARDWARE_TESTING.md](HARDWARE_TESTING.md). An `applied` is the pin, not
> the airflow.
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

## 6. RuleChain: smart features decided on the platform

Everything in sections 1–5 keeps the decisions in the gateway: CoreIOT stores
telemetry and relays the switches a human presses. This section moves two
decisions onto the platform, so the rule fires even with the browser closed.

The chain is exported in this repo:

- [`coreiot/rulechain-homepilot-smart-rules.json`](coreiot/rulechain-homepilot-smart-rules.json)
- [`coreiot/notification-template-high-temperature.json`](coreiot/notification-template-high-temperature.json)

### What it does

```
Root Rule Chain
  Save Timeseries --Success--> [rule chain] HomePilot Smart Rules
                                     |
HomePilot Smart Rules                v
  Vao: moi ban telemetry  (passthrough; the chain's entry point)
    |-- Success --> Nhiet do > 30C                 msg.temperature_c > 30
    |                 |-- True  --> Ghi so do vao metadata
    |                 |                |-- Success --> Canh bao nhiet do cao   (alarm, MAJOR)
    |                 |                                   |-- Created --> Soan lenh bat quat --> RPC setFanState true
    |                 |                                   |-- Created --> Gui thong bao nhiet do   (WEB notification)
    |                 |-- False --> Het nong: xoa canh bao
    |                                  |-- Cleared --> Soan lenh tat quat --> RPC setFanState false
    |
    |-- Success --> Do am > 82%     msg.humidity_pct > 82
                      |-- True  --> Canh bao do am cao  (alarm "High humidity", MINOR)
                      |                |-- Created --> Soan lenh bat den XANH DUONG --> RPC setLightColor #0000FF
                      |-- False --> Het am: xoa canh bao
                                       |-- Cleared --> Soan lenh tat den --> RPC setLightState false
```

Two design points worth keeping:

**The RPC hangs off `Created`, not off the filter.** Telemetry arrives every
five seconds, and `temperature_c > 30` stays true for as long as the room is
warm. Firing the RPC from the filter would send a `setFanState` every five
seconds forever. `TbCreateAlarmNode` emits `Created` only on the
false→true transition and `Updated` thereafter, so gating on `Created` turns a
continuous condition into one command per transition. The alarm is the
de-bounce, and it is also the thing the dashboard can show.

**The reading is lifted into metadata before the alarm node.** After
`TbCreateAlarmNode` the message *body* is the alarm, not the telemetry, so a
notification template that asks for `$[temperature_c]` renders the placeholder
literally — we watched it do exactly that. Metadata survives the node, so
`Ghi so do vao metadata` copies the reading across and the template uses
`${temperature_c}`.

### What it will and will not do to you

Two consequences of the shape above, both deliberate, both worth knowing before
you leave it running:

- **Cooling below 30 °C turns the fan off** — including a fan you turned on by
  hand. The chain has no notion of who asked; it restores what the rule
  implies. If that is wrong for your demo, delete the `Cleared` branch
  (`Het nong: xoa canh bao → Soan lenh tat quat → RPC tat quat`) and the rule
  becomes advisory in one direction only.
- **The motion rule never turns the light off.** It lights the room when
  someone moves in the dark, and when the condition goes away it only clears
  the alarm so the rule can fire again. Switching the light off is a decision
  about whether the room is still occupied, which a single PIR cannot make.

### Schema notes (found against the live platform, not guessed)

A rule node's `type` is the fully-qualified Java class, and its configuration
shape is whatever that class deserializes. Two things are not obvious:

- `TbNotificationNode.templateId` is an **entity id object**, not a string:
  `{"entityType": "NOTIFICATION_TEMPLATE", "id": "<uuid>"}`. A bare UUID string
  is accepted by `POST /api/ruleChain/metadata` (HTTP 200) and then fails at
  node start with `IllegalArgumentException: Can't convert value: ...`, which
  surfaces only as an `ERROR`/`LC_EVENT` rule-node event and a
  *"Rule node ... failed to start"* notification. `targets` in the same node is
  a list of bare UUID strings.
- `debugMode: true` on a node is ignored by this version. Debug is
  `debugSettings: {"failuresEnabled": true, "allEnabledUntil": <epoch ms>}`,
  and the platform **clamps** `allEnabledUntil` to roughly 15 minutes ahead —
  so a request for an hour comes back shortened, and silently.

### Reading the node events when a rule does not fire

```bash
GET /api/events/RULE_NODE/<nodeId>/ERROR?tenantId=<tenantId>&pageSize=20&page=0 \
    &startTime=<ms>&endTime=<ms>&sortProperty=ts&sortOrder=DESC
```

`tenantId` is required (omitting it returns a 400 about the missing parameter),
and the endpoint is `GET` — a `POST` answers 405. `LC_EVENT` carries start
failures, `ERROR` the failures during processing.

The user-facing inbox is `GET /api/notifications` — **plural**.
`GET /api/notification` exists, answers 200, and returns an empty page, which
looks exactly like "the notification was never sent". Pass
`sortProperty=createdTime&sortOrder=DESC`; the default order is not by time.

### Measured, 2026-11-24

Live tenant, real sensor readings from the Yolo UNO sensor node, ambient
temperature 32 °C:

| Check | Result |
|---|---|
| Alarm `High temperature` created on `temperature_c` crossing 30 | **yes**, MAJOR, `ACTIVE_UNACK` |
| `set_fan {"state": "on"}` reaching the gateway with `issued_by: coreiot` | **yes**, 4 transitions, every one `ack_status: applied` |
| Latency alarm → command in the gateway's history | **~0.5 s** (alarm `startTs` 1795533471710, command `created_ts` 1795533472161) |
| WEB notification delivered to the tenant admin inbox | **yes** — *"Thiet bi IOT_Assignment: nhiet do 32.03 do C, vuot nguong 30 do. Quat da duoc bat tu dong."* |
| Placeholder substitution of a real measured value | **yes**, `32.03` is the reading that crossed the threshold |
| Alarm `Motion in the dark` + `set_light {"state": "on"}`, `issued_by: coreiot` | **yes**, `ack_status: applied` |
| One command per transition, not one per telemetry burst | **yes** — 335 telemetry messages, 11 RPCs |
| The gateway keeps showing the controller online between commands | **yes**, 130 s after the last one — a controller's silence used to be read as death (`docs/MQTT_CONTRACT.md`) |

What this does **not** show: the fan motor does not physically spin yet (see
[HARDWARE_TESTING.md](HARDWARE_TESTING.md) — the command path is proven to the
controller's acknowledgement, the motor rail is not). `ack_status: applied` is
the ESP32 saying it set the pin, not a measurement of airflow.

### Setting up the notification itself

A notification needs three things on the platform, and the rule node only
references the last two:

1. **A delivery method.** Ours is `WEB` — the bell in the platform's own UI,
   which needs no credentials. `EMAIL`, `SMS`, `SLACK` and `MOBILE_APP` exist
   too, and each needs its outbound settings filled in under
   **Settings → Notification settings** first. A template that names a method
   with no settings behind it fails at send time, not at save time.
2. **A target** — who receives it. **Notifications → Recipients**. The stock
   *Tenant administrators* target is a `PLATFORM_USERS` target resolving to
   every tenant admin, which is what we use; a narrower one filters by user,
   customer or group.
3. **A template** — what it says. **Notifications → Templates**, type
   `GENERAL`. Each delivery method gets its own subject and body, and two
   placeholder syntaxes are available:

   | Syntax | Reads from | Example |
   |---|---|---|
   | `${key}` | the message **metadata** | `${deviceName}`, `${deviceType}` |
   | `$[key]` | the message **body** | `$[temperature]` |

   Both are confirmed from the platform's own stock templates rather than
   guessed. Which one you need depends on where the node sits: after an alarm
   node the body is the alarm, so a telemetry value has to come from metadata
   (`${temperature_c}`) and must have been put there — see
   `Ghi so do vao metadata` above. A placeholder that resolves to nothing is
   rendered **literally**, which is the symptom to look for.

Our template is `notification-template-high-temperature.json` in this folder.

### Re-importing the chain into another tenant

`rulechain-homepilot-smart-rules.json` has the volatile fields removed (`id`,
`createdTime`, `tenantId`, per-node `ruleChainId`), so **Rule chains → Import**
accepts it. Two references inside it are tenant-specific and must be recreated
first, then edited in the imported chain:

| Node | Field | Points at |
|---|---|---|
| `Gui thong bao nhiet do` | `templateId` | the notification template in this folder |
| `Gui thong bao nhiet do` | `targets` | a notification target; ours is the stock *Tenant administrators* |

Then wire it in: open **Root Rule Chain**, add a *Flow → Rule chain* node
pointing at it, and connect `Save Timeseries --Success-->` to that node. Doing
it after `Save Timeseries` rather than in parallel means a rule never fires on
a reading the platform failed to store.

---

## 6a. Each node as its own device (Gateway API, T15)

Optional, and off by default. It needs the CoreIOT device whose token the
gateway uses to be marked as a gateway:

1. **Entities → Devices →** the gateway's device → edit → tick **Is gateway**.
   Leave *Overwrite activity time for connected device* off.
2. In `.env` add `COREIOT_GATEWAY_MODE=true` and restart the gateway.
3. `curl -s localhost:8000/api/coreiot/status` shows `gateway_mode: true` and
   `gateway_devices` filling up as nodes come online.

CoreIOT then creates one device per node (`esp32-sensor-01`,
`esp32-controller-01`, ...) the first time it is announced, with a device
profile named after its type (`HomePilot sensor node`, `HomePilot controller
node`). Those devices appear under the gateway on its *Relations* tab.

| Direction | Topic |
|---|---|
| Gateway → CoreIOT | `v1/gateway/connect`, `v1/gateway/disconnect` |
| Gateway → CoreIOT | `v1/gateway/telemetry`, `v1/gateway/attributes` |
| CoreIOT → Gateway | `v1/gateway/rpc` |
| Gateway → CoreIOT | `v1/gateway/rpc` (reply, carries `device` and `id`) |

A two-way RPC sent from a node's own dashboard widget is routed by device: a
controller takes `setFanState`, `setLightState`, `setLightColor` and the read
methods; a sensor node only answers `getTelemetry` / `getValue`. The gateway's
own device keeps everything in sections 3–6, so nothing set up before has to
change.

---

## 7. If it does not connect

| Symptom | Likely cause |
|---|---|
| `Not authorized` in `last_error` | Wrong access token, or it was regenerated |
| Connection times out | Port 1883 blocked outbound; try from the same host with `mosquitto_pub -h app.coreiot.io -u <token> -t v1/devices/me/telemetry -m '{"x":1}'` |
| Connected, no data on the platform | Telemetry only flows when a device is publishing — check `/api/devices` shows one online first |
| RPC does nothing | Check the method name against §4; `/api/coreiot/rpc/simulate` will tell you if it is in the table |

---

## 8. Security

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
