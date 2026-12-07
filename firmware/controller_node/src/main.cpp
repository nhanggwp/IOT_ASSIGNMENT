// HomePilot controller node -- RGB light, fan and LCD, driven over MQTT.
//
// The command path is the part worth reading carefully, because the whole
// system's honesty rests on it:
//
//   1. a command arrives on the broadcast or the targeted topic
//   2. its envelope is parsed and its schema checked
//   3. expires_at is honoured -- a command that sat in a queue through a
//      network outage must NOT fire ten minutes late
//   4. command_id is checked against a ring of ids already applied; a
//      redelivery is acked "duplicate" and the hardware is left alone
//   5. parameters are validated BEFORE anything moves
//   6. the hardware is driven
//   7. an ack is published, then the new state, retained
//
// Order matters at step 7: the ack is what unblocks the gateway's waiting
// caller, and the retained state is what a dashboard connecting later reads.
// Publishing state first would let a dashboard show a change the gateway has
// not yet confirmed.
//
// Nothing here reports success it has not achieved. If the LCD is missing, a
// set_lcd command is acked "error" rather than "applied"; if the fan driver
// has no speed control, the state message reports the speed actually set.

#include <Arduino.h>

#include <atomic>
#include <WebServer.h>
#include <Wire.h>
#include <esp_now.h>
#include <esp_wifi.h>

#include "homepilot_board.h"
#include "homepilot_dedup.h"
#include "homepilot_espnow.h"
#include "homepilot_lcd.h"
#include "homepilot_messages.h"
#include "homepilot_net.h"
#include "homepilot_protocol.h"
#include "homepilot_pwm.h"

#if __has_include("secrets.h")
#include "secrets.h"
#else
#warning "src/secrets.h not found -- building with placeholders; copy secrets_example.h"
#define HP_WIFI_SSID "CHANGEME"
#define HP_WIFI_PASSWORD "CHANGEME"
#define HP_MQTT_HOST "192.168.1.10"
#define HP_MQTT_PORT 1883
#define HP_MQTT_USER ""
#define HP_MQTT_PASSWORD ""
#define HP_DEVICE_ID "esp32-controller-01"
#endif

using namespace homepilot;

#ifdef HP_OTA_MINOR
#include "controller_ota.h"
static constexpr const char* FIRMWARE_VERSION = ota::version;
#else
static constexpr const char* FIRMWARE_VERSION = "controller-0.4.0";
#endif

// ------------------------------------------------------------ local rules --
// The rules that run on this node from ESP-NOW sensor data alone, with no
// gateway, broker or cloud in the loop. Thresholds match the CoreIOT RuleChain
// (docs/coreiot/rulechain-homepilot-smart-rules.json) so the two never argue
// about what "hot" or "dark" means; every one can be overridden in build_flags.
//
//   HP_LOCAL_RULES_MODE  0 = off
//                        1 = only while MQTT is down (the old fallback)
//                        2 = always (default) -- see "ownership" below
#ifndef HP_LOCAL_RULES_MODE
#define HP_LOCAL_RULES_MODE 2
#endif
#ifndef HP_RULE_DARK_RAW
#define HP_RULE_DARK_RAW 500          // light_raw below this is dark (RuleChain: < 500)
#endif
#ifndef HP_RULE_HOT_C
#define HP_RULE_HOT_C 30.0f           // fan on above this (RuleChain: > 30)
#endif
#ifndef HP_RULE_COOL_C
#define HP_RULE_COOL_C 28.0f          // fan the rule started goes off below this
#endif
#ifndef HP_RULE_LIGHT_IDLE_MS
#define HP_RULE_LIGHT_IDLE_MS 60000   // light the rule lit goes off after this long with no motion
#endif
#ifndef HP_RULE_MANUAL_HOLD_MS
#define HP_RULE_MANUAL_HOLD_MS 300000 // rules leave an actuator alone this long after a command
#endif
#ifndef HP_RULE_PEER_STALE_MS
#define HP_RULE_PEER_STALE_MS 15000   // sensor data older than this is not acted on
#endif

// Who last moved an actuator. This is what keeps the local rules from fighting
// a person or the rest of the system. Commands split by the `issued_by` they
// carry:
//
//   a person (user, llm, this node's web page)  -> HELD for HP_RULE_MANUAL_HOLD_MS;
//                                                  the rules do not touch it
//   another automation (automation, coreiot)    -> AUTO; the rules may switch
//                                                  it off, like their own
//
// The second class matters because the CoreIOT RuleChain sends "light on" on
// every dark-and-moving sample and never sends "light off". Treated as a
// person, that held the light forever and R2 could never put it out.
// "coreiot" includes a CoreIOT dashboard switch, which cannot be told apart
// from a RuleChain RPC -- and a dashboard "off" is overridden by the RuleChain
// within one telemetry period anyway, so nothing is lost.
enum Owner : uint8_t {
  OWNER_NONE = 0,
  OWNER_RULE = 1,
  OWNER_REMOTE = 2,  // an MQTT command from a person: dashboard, LLM, voice
  OWNER_HTTP = 3,    // this node's own web page
  OWNER_AUTO = 4,    // an MQTT command from gateway automation or CoreIOT
};

static const char* ownerName(uint8_t o) {
  switch (o) {
    case OWNER_RULE:   return "rule";
    case OWNER_REMOTE: return "remote";
    case OWNER_HTTP:   return "http";
    case OWNER_AUTO:   return "automation";
    default:           return "none";
  }
}

// Maps a command's issued_by to an owner. Anything unrecognised -- including a
// command with no issued_by -- is treated as a person, the safe side.
static uint8_t ownerForOrigin(const char* issuedBy) {
  if (issuedBy != nullptr &&
      (strcmp(issuedBy, "automation") == 0 || strcmp(issuedBy, "coreiot") == 0)) {
    return OWNER_AUTO;
  }
  return OWNER_REMOTE;
}

// What the rules may switch OFF: their own work, and another automation's.
static bool rulesMaySwitchOff(uint8_t owner) {
  return owner == OWNER_RULE || owner == OWNER_AUTO;
}

struct Ownership {
  uint8_t owner = OWNER_NONE;
  uint32_t sinceMs = 0;
};

static String g_deviceId = HP_DEVICE_ID;
static uint32_t g_seq = 0;

static LightState g_light;
static FanState g_fan;
static char g_lcdLine1[17] = "HomePilot";
static char g_lcdLine2[17] = "booting...";

// How long a set_lcd message stays up before the display returns to the
// sensor readings.
#ifndef HP_LCD_MESSAGE_MS
#define HP_LCD_MESSAGE_MS 30000
#endif
static volatile uint32_t g_lcdMessageUntil = 0;
static volatile bool g_lcdDirty = false;

static CommandDeduper<32> g_dedup;
static Lcd g_lcd;
static WebServer g_http(80);
static SemaphoreHandle_t g_stateMutex = nullptr;

// Mirrored from the sensor node over ESP-NOW, for the local rules. Written by
// the receive callback on the Wi-Fi task; each field is one aligned word.
static volatile float g_peerTempC = NAN;
static volatile float g_peerHumidity = NAN;
static volatile int g_peerLightRaw = -1;
static volatile bool g_peerMotion = false;
static volatile uint32_t g_peerLastMs = 0;
static volatile uint32_t g_peerLastMotionMs = 0;
static volatile uint32_t g_peerSeq = 0;
static volatile bool g_peerMacPending = false;
static uint8_t g_peerMac[6] = {0};
static bool g_peerKnown = false;
static std::atomic<uint32_t> g_espnowRx{0};
static std::atomic<uint32_t> g_espnowBad{0};
static std::atomic<uint32_t> g_espnowTx{0};
static std::atomic<uint32_t> g_espnowTxFail{0};
static uint32_t g_espnowStateSeq = 1;

static bool g_rulesEnabled = HP_LOCAL_RULES_MODE != 0;
static Ownership g_lightOwner;
static Ownership g_fanOwner;
static uint8_t g_lastRule = espnow::RULE_NONE;
static uint32_t g_lastRuleMs = 0;
static uint32_t g_rulesFired = 0;

static TaskHandle_t g_rulesTask = nullptr;

// Set by anything that changes the actuators outside the MQTT task (a rule,
// the HTTP page); task_mqtt publishes the retained state. PubSubClient is not
// thread-safe, so only the task that runs g_net.loop() may publish.
static volatile bool g_statePending = false;

static uint32_t g_commandsHandled = 0;
static uint32_t g_duplicatesRejected = 0;
static uint32_t g_expiredRejected = 0;

static Net::Config makeNetConfig() {
  Net::Config cfg;
  cfg.wifiSsid = HP_WIFI_SSID;
  cfg.wifiPassword = HP_WIFI_PASSWORD;
  cfg.mqttHost = HP_MQTT_HOST;
  cfg.mqttPort = HP_MQTT_PORT;
  cfg.mqttUser = HP_MQTT_USER;
  cfg.mqttPassword = HP_MQTT_PASSWORD;
  cfg.clientId = String("homepilot-") + g_deviceId;
  cfg.lastWillTopic = statusTopic(g_deviceId);
  char will[256];
  buildLastWill(will, sizeof(will), g_deviceId, ROLE_CONTROLLER, FIRMWARE_VERSION);
  cfg.lastWillPayload = String(will);
  return cfg;
}

static Net g_net(makeNetConfig());

// ------------------------------------------------------------- actuators --
#if HP_LED_MODE == HP_LED_MODE_WS2812
#ifndef HP_WS2812_COUNT
#define HP_WS2812_COUNT 1
#endif
// Writes one colour to every pixel of the chain. The core's neopixelWrite()
// sends a single pixel, which on a module with several WS2812s in series
// drives only the first: the rest keep whatever they latched, and one of the
// Yolo:Bit module's four stayed lit through every command that way. Sending
// more pixels than the chain has is harmless -- the extra bits fall off the
// end -- so the count only has to be at least the real one.
static void writePixels(uint8_t r, uint8_t g, uint8_t b) {
  static rmt_data_t bits[24 * HP_WS2812_COUNT];
  const uint8_t grb[3] = {g, r, b};  // WS2812 wire order
  size_t i = 0;
  for (int px = 0; px < HP_WS2812_COUNT; px++) {
    for (int c = 0; c < 3; c++) {
      for (int bit = 7; bit >= 0; bit--) {
        const bool one = grb[c] & (1 << bit);
        bits[i].level0 = 1;
        bits[i].duration0 = one ? 8 : 4;  // 100 ns ticks: 0.8 / 0.4 us high
        bits[i].level1 = 0;
        bits[i].duration1 = one ? 4 : 8;
        i++;
      }
    }
  }
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  static bool ready = false;
  if (!ready) ready = rmtInit(HP_PIN_WS2812, RMT_TX_MODE, RMT_MEM_NUM_BLOCKS_2, 10000000);
  if (ready) rmtWrite(HP_PIN_WS2812, bits, i, RMT_WAIT_FOR_EVER);
#else
  static rmt_obj_t* rmt = nullptr;
  if (rmt == nullptr) {
    rmt = rmtInit(HP_PIN_WS2812, RMT_TX_MODE, RMT_MEM_128);
    if (rmt != nullptr) rmtSetTick(rmt, 100);
  }
  if (rmt != nullptr) rmtWriteBlocking(rmt, bits, i);
#endif
}
#endif

static void applyLight() {
#if HP_LED_MODE == HP_LED_MODE_PWM
  // Brightness scales the colour rather than using a separate dimmer: with
  // three PWM channels there is no other way, and it keeps the hue right.
  const float scale = g_light.on ? (float)g_light.brightness / 100.0f : 0.0f;
  pwmWrite(HP_PIN_LED_R, HP_LEDC_CH_LED_R, (uint32_t)(g_light.r * scale));
  pwmWrite(HP_PIN_LED_G, HP_LEDC_CH_LED_G, (uint32_t)(g_light.g * scale));
  pwmWrite(HP_PIN_LED_B, HP_LEDC_CH_LED_B, (uint32_t)(g_light.b * scale));
#else
  const uint8_t scale = g_light.on ? g_light.brightness : 0;
  writePixels((g_light.r * scale) / 100, (g_light.g * scale) / 100, (g_light.b * scale) / 100);
#endif
}

#if HP_FAN_HAS_SPEED_CONTROL
// Whether LEDC actually granted a timer and channel for the fan pin at boot.
// pwmAttach returns that and the old code threw the answer away: after a
// refused attach, ledcWrite writes into nothing, so the pin stays low while
// the node reports the fan running at whatever speed was asked for. A fan that
// does not turn while /status insists it is at 100% is the worst kind of bug
// to chase on a bench, so a refused channel now falls back to plain on/off --
// and says so, in /status, rather than reporting a speed it cannot deliver.
static bool g_fanPwmAttached = false;
#endif

static void applyFan() {
#if HP_FAN_HAS_SPEED_CONTROL
  if (g_fanPwmAttached) {
    const uint32_t duty = g_fan.on ? (g_fan.speed * HP_PWM_MAX) / 100 : 0;
    pwmWrite(HP_PIN_FAN_PWM, HP_LEDC_CH_FAN, duty);
    g_fan.speedControllable = true;
    return;
  }
#endif
  // A relay driver, or a PWM channel we did not get: on or off, nothing
  // between. The reported speed is forced to what the hardware can actually
  // do, so the dashboard does not show a 40% that means 100%.
  digitalWrite(HP_PIN_FAN_PWM, g_fan.on ? HIGH : LOW);
  g_fan.speed = g_fan.on ? 100 : 0;
  g_fan.speedControllable = false;
}

static void refreshLcd() {
  if (!g_lcd.available()) return;
  g_lcd.printLine(0, g_lcdLine1);
  g_lcd.printLine(1, g_lcdLine2);
}

static void publishState() {
  char buf[512];
  const size_t len = buildState(buf, sizeof(buf), g_deviceId, g_seq++, g_light, g_fan,
                                g_lcdLine1, FIRMWARE_VERSION);
  if (len == 0 || len >= sizeof(buf)) {
    Serial.println("[mqtt] state did not fit its buffer");
    return;
  }
  // Retained: a dashboard or gateway that connects later learns the current
  // state immediately instead of waiting for the next change.
  g_net.publish(stateTopic(g_deviceId), buf, /*retain=*/true);
}

static void publishAck(const String& commandId, const char* status, const char* error) {
  char buf[320];
  buildAck(buf, sizeof(buf), g_deviceId, g_seq++, commandId, status, error);
  g_net.publish(ackTopic(g_deviceId), buf);
}

static void publishOnline() {
  char buf[320];
  buildStatus(buf, sizeof(buf), g_deviceId, g_seq++, true, ROLE_CONTROLLER, "boot",
              g_net.ip().c_str(), FIRMWARE_VERSION);
  g_net.publish(statusTopic(g_deviceId), buf, /*retain=*/true);
  publishState();
}

// ---------------------------------------------------------- command logic --
// Returns an ack status; fills `error` when rejecting. Validation happens
// entirely before any hardware is touched, so a bad parameter cannot leave the
// light changed and the fan not.
static const char* applyCommand(const String& action, JsonObjectConst params,
                                const char** error) {
  *error = nullptr;

  if (action == ACTION_SET_LIGHT) {
    const char* state = params["state"] | "";
    if (strcmp(state, "on") != 0 && strcmp(state, "off") != 0) {
      *error = "set_light requires state \"on\" or \"off\"";
      return ACK_REJECTED;
    }
    uint8_t r = g_light.r, g = g_light.g, b = g_light.b;
    if (params["color"].is<JsonObjectConst>()) {
      JsonObjectConst c = params["color"];
      const int cr = c["r"] | -1, cg = c["g"] | -1, cb = c["b"] | -1;
      if (cr < 0 || cr > 255 || cg < 0 || cg > 255 || cb < 0 || cb > 255) {
        *error = "color channels must each be 0-255";
        return ACK_REJECTED;
      }
      r = (uint8_t)cr; g = (uint8_t)cg; b = (uint8_t)cb;
    }
    uint8_t brightness = g_light.brightness;
    if (!params["brightness"].isNull()) {
      const int br = params["brightness"] | -1;
      if (br < 0 || br > 100) {
        *error = "brightness must be 0-100";
        return ACK_REJECTED;
      }
      brightness = (uint8_t)br;
    }

    g_light.on = strcmp(state, "on") == 0;
    // Turning on with no colour yet set would light nothing at all, which
    // looks exactly like a failure. White is the sane default.
    if (g_light.on && r == 0 && g == 0 && b == 0) {
      r = g = b = 255;
    }
    g_light.r = r; g_light.g = g; g_light.b = b;
    g_light.brightness = brightness;
    applyLight();
    return ACK_APPLIED;
  }

  if (action == ACTION_SET_FAN) {
    const char* state = params["state"] | "";
    if (strcmp(state, "on") != 0 && strcmp(state, "off") != 0) {
      *error = "set_fan requires state \"on\" or \"off\"";
      return ACK_REJECTED;
    }
    int speed = params["speed"] | -1;
    if (speed != -1 && (speed < 0 || speed > 100)) {
      *error = "speed must be 0-100";
      return ACK_REJECTED;
    }
    g_fan.on = strcmp(state, "on") == 0;
    if (!g_fan.on) {
      g_fan.speed = 0;
    } else {
      // "on" with no speed, or on at 0, means full: a fan told to run at 0
      // would sit still while the dashboard claimed it was on.
      g_fan.speed = (speed <= 0) ? 100 : (uint8_t)speed;
    }
    applyFan();
    return ACK_APPLIED;
  }

  if (action == ACTION_SET_LCD) {
    if (!g_lcd.available()) {
      // Honesty: no display, so no claim that the text was shown.
      *error = "no LCD is connected to this node";
      return ACK_ERROR;
    }
    const char* line1 = params["line1"] | "";
    const char* line2 = params["line2"] | "";
    strlcpy(g_lcdLine1, line1, sizeof(g_lcdLine1));
    strlcpy(g_lcdLine2, line2, sizeof(g_lcdLine2));
    // Shown for a while, then the display goes back to the sensor readings.
    // task_actuator does the drawing, so only one task ever talks to the LCD.
    g_lcdMessageUntil = millis() + HP_LCD_MESSAGE_MS;
    g_lcdDirty = true;
    return ACK_APPLIED;
  }

  if (action == ACTION_REQUEST_STATE) {
    return ACK_ACCEPTED;  // state is published by the caller after the ack
  }

  if (action == ACTION_IDENTIFY) {
    // Blocking blink, deliberately: identify is a human-in-the-loop action and
    // nothing else needs to happen for two seconds.
    const LightState saved = g_light;
    for (uint8_t i = 0; i < 6; i++) {
      g_light.on = (i % 2) == 0;
      g_light.r = 255; g_light.g = 255; g_light.b = 255;
      applyLight();
      delay(150);
    }
    g_light = saved;
    applyLight();
    return ACK_APPLIED;
  }

  if (action == ACTION_REBOOT) {
    // Ack first: after esp_restart() nothing can be sent, and a reboot the
    // gateway never hears about looks like the node died.
    return ACK_ACCEPTED;
  }

  *error = "unsupported action";
  return ACK_REJECTED;
}

static void handleCommand(const uint8_t* payload, unsigned int len) {
  Command cmd;
  parseCommand(cmd, payload, len);
  if (!cmd.valid) {
    Serial.printf("[cmd] dropped: %s\n", cmd.error);
    // No command_id means no one is waiting on a specific ack, and acking an
    // unparsable message to a topic we guessed would be noise.
    return;
  }

  // Expiry. `expires_at` is gateway wall-clock milliseconds and this node has
  // no synchronised clock, so an absolute comparison is not possible. What IS
  // reliable is the gateway's own ts in the same message: if the gateway
  // already considered the command expired when it sent it, drop it. The
  // gateway's command_timeout_s is the real backstop.
  const uint64_t ts = cmd.doc["ts"] | (uint64_t)0;
  const uint64_t expiresAt = cmd.doc["expires_at"] | (uint64_t)0;
  if (expiresAt != 0 && ts != 0 && expiresAt <= ts) {
    g_expiredRejected++;
    Serial.printf("[cmd] %s expired before it was sent\n", cmd.commandId.c_str());
    publishAck(cmd.commandId, ACK_REJECTED, "command had already expired");
    return;
  }

  if (!g_dedup.admit(cmd.commandId.c_str())) {
    g_duplicatesRejected++;
    Serial.printf("[cmd] %s is a duplicate -- not re-applying\n", cmd.commandId.c_str());
    publishAck(cmd.commandId, ACK_DUPLICATE, nullptr);
    return;
  }

  const char* error = nullptr;
  const char* status = ACK_REJECTED;
  if (xSemaphoreTake(g_stateMutex, pdMS_TO_TICKS(1000)) == pdTRUE) {
    status = applyCommand(cmd.action, cmd.params(), &error);
    xSemaphoreGive(g_stateMutex);
  } else {
    status = ACK_ERROR;
    error = "node busy; state lock not acquired";
  }

  g_commandsHandled++;
  Serial.printf("[cmd] %s %s -> %s%s%s\n", cmd.action.c_str(), cmd.commandId.c_str(),
                status, error ? ": " : "", error ? error : "");

  // A command that moved the light or fan records who moved it: a person's
  // command holds it against the local rules, another automation's does not
  // (see Owner above).
  if (strcmp(status, ACK_APPLIED) == 0) {
    const uint8_t owner = ownerForOrigin(cmd.doc["issued_by"] | "");
    if (cmd.action == ACTION_SET_LIGHT) {
      g_lightOwner = {owner, millis()};
    } else if (cmd.action == ACTION_SET_FAN) {
      g_fanOwner = {owner, millis()};
    }
  }

  publishAck(cmd.commandId, status, error);
  if (strcmp(status, ACK_APPLIED) == 0 || cmd.action == ACTION_REQUEST_STATE) {
    publishState();
  }
  if (cmd.action == ACTION_REBOOT && strcmp(status, ACK_ACCEPTED) == 0) {
    delay(250);  // let the ack leave the radio
    esp_restart();
  }
}

static void onMqttMessage(const char* topic, const uint8_t* payload, unsigned int len) {
  (void)topic;
  handleCommand(payload, len);
}

// ------------------------------------------------------------- ESP-NOW rx --
// Runs on the Wi-Fi task: copy, then wake task_rules, which evaluates the rules
// and sends the reply. Nothing slow and no peer-table changes happen here.
#if ESP_IDF_VERSION_MAJOR >= 5
static void onEspNowRecv(const esp_now_recv_info_t* info, const uint8_t* data, int len) {
  const uint8_t* peerMac = info ? info->src_addr : nullptr;
#else
static void onEspNowRecv(const uint8_t* peerMac, const uint8_t* data, int len) {
#endif
  if (!espnow::isFrame(data, len, espnow::FRAME_SENSOR, sizeof(espnow::SensorFrame))) {
    g_espnowBad++;
    return;  // another group's broadcast, or a version we do not speak
  }
  espnow::SensorFrame f;
  memcpy(&f, data, sizeof(f));

  const uint32_t now = millis();
  g_peerTempC = espnow::decodeTemp(f.tempCenti);
  g_peerHumidity = espnow::decodeHumidity(f.humidityCenti);
  g_peerLightRaw = f.lightRaw;
  g_peerMotion = f.motion == 1;
  if (f.motion == 1) g_peerLastMotionMs = now;
  g_peerSeq = f.hdr.seq;
  g_peerLastMs = now;
  g_espnowRx++;

  if (!g_peerKnown && !g_peerMacPending && peerMac != nullptr) {
    memcpy(g_peerMac, peerMac, 6);
    g_peerMacPending = true;
  }
  if (g_rulesTask != nullptr) xTaskNotifyGive(g_rulesTask);
}

static void onEspNowSent(HP_ESPNOW_SEND_CB_ARG info, esp_now_send_status_t status) {
  (void)info;
  if (status != ESP_NOW_SEND_SUCCESS) g_espnowTxFail++;
}

// Reply to the sensor node with what the actuators are doing and which rule
// moved them last. Echoing the sensor's seq lets the sensor time the round trip.
static void sendStateToSensor() {
  if (!g_peerKnown) return;
  espnow::StateFrame st = {};
  espnow::fillHeader(st.hdr, espnow::FRAME_STATE, g_espnowStateSeq++);
  st.ackSeq = g_peerSeq;
  st.lightOn = g_light.on;
  st.fanOn = g_fan.on;
  st.fanSpeed = g_fan.speed;
  st.lastRule = g_lastRule;
  st.rulesEnabled = g_rulesEnabled;
  st.lightOwner = g_lightOwner.owner;
  st.fanOwner = g_fanOwner.owner;
  if (esp_now_send(g_peerMac, (const uint8_t*)&st, sizeof(st)) == ESP_OK) {
    g_espnowTx++;
  } else {
    g_espnowTxFail++;
  }
}

// ---------------------------------------------------------- local HTTP API --
// Exists so the hardware can be exercised with the gateway or the broker down
// -- the first thing you want when a node seems unresponsive. It deliberately
// does NOT publish MQTT state for local changes beyond the normal path, so the
// gateway's view still comes only from the device's own retained state.
static void httpStatus() {
  JsonDocument doc;
  doc["device_id"] = g_deviceId;
  doc["firmware"] = FIRMWARE_VERSION;
  doc["uptime_s"] = millis() / 1000;
  doc["free_heap"] = ESP.getFreeHeap();
  doc["board_profile"] = HP_BOARD;
  doc["mqtt_connected"] = g_net.connected();
  doc["wifi_rssi"] = g_net.rssi();
  doc["ip"] = g_net.ip();

  JsonObject light = doc["light"].to<JsonObject>();
  light["state"] = g_light.on ? "on" : "off";
  light["r"] = g_light.r; light["g"] = g_light.g; light["b"] = g_light.b;
  light["brightness"] = g_light.brightness;

  JsonObject fan = doc["fan"].to<JsonObject>();
  fan["state"] = g_fan.on ? "on" : "off";
  fan["speed"] = g_fan.speed;
  fan["speed_controllable"] = g_fan.speedControllable;

  JsonObject counters = doc["counters"].to<JsonObject>();
  counters["commands_handled"] = g_commandsHandled;
  counters["duplicates_rejected"] = g_duplicatesRejected;
  counters["expired_rejected"] = g_expiredRejected;
  counters["mqtt_published"] = g_net.publishedCount();
  counters["mqtt_failed"] = g_net.failedCount();
  counters["mqtt_reconnects"] = g_net.reconnectCount();

  JsonObject peer = doc["espnow_peer"].to<JsonObject>();
  peer["age_ms"] = g_peerLastMs == 0 ? -1 : (long)(millis() - g_peerLastMs);
  if (!isnan(g_peerTempC)) peer["temperature_c"] = g_peerTempC;
  if (!isnan(g_peerHumidity)) peer["humidity_pct"] = g_peerHumidity;
  peer["light_raw"] = g_peerLightRaw;
  peer["motion"] = g_peerMotion;
  peer["seq"] = g_peerSeq;
  if (g_peerKnown) {
    char mac[18];
    snprintf(mac, sizeof(mac), "%02X:%02X:%02X:%02X:%02X:%02X", g_peerMac[0], g_peerMac[1],
             g_peerMac[2], g_peerMac[3], g_peerMac[4], g_peerMac[5]);
    peer["mac"] = mac;
  }
  peer["frames_rx"] = g_espnowRx.load();
  peer["frames_bad"] = g_espnowBad.load();
  peer["replies_tx"] = g_espnowTx.load();
  peer["replies_failed"] = g_espnowTxFail.load();

  const uint32_t nowMs = millis();
  JsonObject rules = doc["local_rules"].to<JsonObject>();
  rules["mode"] = HP_LOCAL_RULES_MODE;
  rules["enabled"] = g_rulesEnabled;
  rules["active_now"] = g_rulesEnabled && (HP_LOCAL_RULES_MODE == 2 || !g_net.connected());
  rules["last_rule"] = espnow::ruleName(g_lastRule);
  rules["last_rule_age_ms"] = g_lastRuleMs == 0 ? -1 : (long)(nowMs - g_lastRuleMs);
  rules["fired"] = g_rulesFired;
  rules["light_owner"] = ownerName(g_lightOwner.owner);
  rules["fan_owner"] = ownerName(g_fanOwner.owner);
  JsonObject th = rules["thresholds"].to<JsonObject>();
  th["dark_raw_below"] = HP_RULE_DARK_RAW;
  th["fan_on_above_c"] = HP_RULE_HOT_C;
  th["fan_off_below_c"] = HP_RULE_COOL_C;
  th["light_idle_off_ms"] = HP_RULE_LIGHT_IDLE_MS;
  th["command_hold_ms"] = HP_RULE_MANUAL_HOLD_MS;

  // The firmware states its own GPIO assignments, so wiring can be checked
  // against what is running rather than against what a doc claims is running.
  JsonObject pins = doc["pins"].to<JsonObject>();
  pins["fan_pwm"] = HP_PIN_FAN_PWM;
#if HP_FAN_HAS_DIRECTION
  pins["fan_dir"] = HP_PIN_FAN_DIR;
#endif
#if HP_LED_MODE == HP_LED_MODE_PWM
  pins["led_r"] = HP_PIN_LED_R;
  pins["led_g"] = HP_PIN_LED_G;
  pins["led_b"] = HP_PIN_LED_B;
#else
  pins["ws2812"] = HP_PIN_WS2812;
#endif
  pins["i2c_sda"] = HP_PIN_I2C_SDA;
  pins["i2c_scl"] = HP_PIN_I2C_SCL;
#if HP_STATUS_LED_ENABLED
  pins["status_led"] = HP_PIN_STATUS_LED;
#endif
  pins["fan_speed_control"] = (bool)HP_FAN_HAS_SPEED_CONTROL;
#if HP_FAN_HAS_SPEED_CONTROL
  // Reported apart from the build flag: asking for PWM and getting it are
  // different things, and only the second makes the fan obey a speed.
  pins["fan_pwm_attached"] = g_fanPwmAttached;
#endif

  doc["lcd_available"] = g_lcd.available();

#ifdef HP_OTA_MINOR
  JsonObject ota = doc["ota"].to<JsonObject>();
  ota["running_slot"] = ota::runningSlot();
  ota["installed_via_coreiot_ota"] = ota::viaOta();
#endif

  String out;
  serializeJson(doc, out);
  g_http.send(200, "application/json", out);
}

// GET /light?state=on&r=0&g=0&b=255   -- a browser can drive it, no tooling
static void httpLight() {
  if (!g_http.hasArg("state")) {
    g_http.send(400, "application/json", "{\"error\":\"state=on|off required\"}");
    return;
  }
  const String state = g_http.arg("state");
  if (state != "on" && state != "off") {
    g_http.send(400, "application/json", "{\"error\":\"state must be on or off\"}");
    return;
  }
  // Same lock as the MQTT command path and the rules task: three writers now
  // share g_light, and a half-applied colour is a visible glitch.
  if (xSemaphoreTake(g_stateMutex, pdMS_TO_TICKS(1000)) != pdTRUE) {
    g_http.send(503, "application/json", "{\"error\":\"node busy; state lock not acquired\"}");
    return;
  }
  g_light.on = (state == "on");
  if (g_http.hasArg("r")) g_light.r = (uint8_t)constrain(g_http.arg("r").toInt(), 0, 255);
  if (g_http.hasArg("g")) g_light.g = (uint8_t)constrain(g_http.arg("g").toInt(), 0, 255);
  if (g_http.hasArg("b")) g_light.b = (uint8_t)constrain(g_http.arg("b").toInt(), 0, 255);
  if (g_light.on && g_light.r == 0 && g_light.g == 0 && g_light.b == 0) {
    g_light.r = g_light.g = g_light.b = 255;
  }
  applyLight();
  g_lightOwner = {OWNER_HTTP, millis()};
  xSemaphoreGive(g_stateMutex);
  g_statePending = true;  // keep the gateway's view truthful about a local change
  if (g_rulesTask != nullptr) xTaskNotifyGive(g_rulesTask);  // tell the sensor too
  httpStatus();
}

static void httpFan() {
  if (!g_http.hasArg("state")) {
    g_http.send(400, "application/json", "{\"error\":\"state=on|off required\"}");
    return;
  }
  if (xSemaphoreTake(g_stateMutex, pdMS_TO_TICKS(1000)) != pdTRUE) {
    g_http.send(503, "application/json", "{\"error\":\"node busy; state lock not acquired\"}");
    return;
  }
  g_fan.on = g_http.arg("state") == "on";
  if (g_http.hasArg("speed")) {
    g_fan.speed = (uint8_t)constrain(g_http.arg("speed").toInt(), 0, 100);
  } else if (g_fan.on && g_fan.speed == 0) {
    g_fan.speed = 100;
  }
  applyFan();
  g_fanOwner = {OWNER_HTTP, millis()};
  xSemaphoreGive(g_stateMutex);
  g_statePending = true;
  if (g_rulesTask != nullptr) xTaskNotifyGive(g_rulesTask);
  httpStatus();
}

// GET /rules?enabled=0|1  -- switch the local ESP-NOW rules at runtime, so a
// demo can show the same motion doing nothing, then lighting the LED.
// GET /rules?release=1    -- hand both actuators back to the rules now
// instead of waiting out the command hold.
static void httpRules() {
  if (g_http.hasArg("enabled")) {
    if (HP_LOCAL_RULES_MODE == 0) {
      g_http.send(409, "application/json",
                  "{\"error\":\"built with HP_LOCAL_RULES_MODE=0; rules are compiled off\"}");
      return;
    }
    g_rulesEnabled = g_http.arg("enabled").toInt() != 0;
    Serial.printf("[rules] %s from the web page\n", g_rulesEnabled ? "enabled" : "disabled");
  }
  if (g_http.hasArg("release") && g_http.arg("release").toInt() != 0) {
    g_lightOwner = {OWNER_NONE, millis()};
    g_fanOwner = {OWNER_NONE, millis()};
    Serial.println("[rules] actuators released back to the rules");
  }
  if (g_rulesTask != nullptr) xTaskNotifyGive(g_rulesTask);
  httpStatus();
}

// ---- / : the on-device page (T07) ----------------------------------------
// A self-contained page served from flash: no CDN, no gateway, no internet,
// so it still works when the router has no uplink. It only calls the JSON
// endpoints below, so the page and a curl user see the same state. Colours
// and shapes follow the HomePilot design system; the fonts fall back to the
// system ones because the board serves no font files.
static const char kIndexHtml[] PROGMEM = R"HTML(<!doctype html>
<html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>HomePilot controller</title><style>
:root{--mist:#C9E1E6;--surface:#EBF2F2;--ink:#23232D;--cyan:#09EFF8;--purple:#4F18E9;--pink:#E31665}
*{box-sizing:border-box}[hidden]{display:none!important}body{margin:0;background:var(--mist);color:var(--ink);font:16px "DM Sans",system-ui,sans-serif;padding:20px}
h1,h2{font-family:Fraunces,Georgia,serif;font-weight:600;margin:0 0 12px}h1{font-size:28px}h2{font-size:20px}
.grid{display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));max-width:960px}
.card{background:var(--surface);border-radius:30px;padding:24px}
.metric{display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid var(--mist)}
.metric b{font-size:20px}.row{display:flex;gap:10px;flex-wrap:wrap;margin-top:12px}
button{min-height:48px;min-width:96px;padding:0 24px;border:0;border-radius:999px;font-weight:600;font-size:16px;font-family:inherit;cursor:pointer;color:#fff;background:var(--purple)}
button.off{background:var(--ink)}button.alt{background:var(--pink)}
.pill{display:inline-block;padding:4px 14px;border-radius:999px;background:var(--ink);color:#fff;font-size:14px}
.pill.on{background:var(--cyan);color:var(--ink)}.pill.pink{background:var(--pink)}h1 .pill{font:600 18px "DM Sans",system-ui,sans-serif;vertical-align:middle;padding:6px 16px}input[type=range]{width:100%;height:48px;accent-color:var(--purple)}
#err{color:var(--pink);min-height:20px}small{opacity:.7}
</style></head><body>
<h1>HomePilot controller <span id="ver" class="pill">-</span> <span id="ota" class="pill pink" hidden>Đã cập nhật qua OTA từ CoreIOT</span></h1><p><small id="meta">loading...</small></p><p id="err"></p>
<div class="grid">
<div class="card"><h2>Cảm biến (ESP-NOW)</h2>
<div class="metric">Nhiệt độ<b id="t">-</b></div><div class="metric">Độ ẩm<b id="h">-</b></div>
<div class="metric">Ánh sáng (raw)<b id="l">-</b></div><div class="metric">Chuyển động<b id="m">-</b></div>
<div class="metric">Khung gần nhất<b id="age">-</b></div></div>
<div class="card"><h2>Đèn <span id="ls" class="pill">-</span></h2>
<div class="row"><button onclick="go('/light?state=on')">Bật</button><button class="off" onclick="go('/light?state=off')">Tắt</button></div></div>
<div class="card"><h2>Quạt <span id="fs" class="pill">-</span></h2>
<input type="range" id="sp" min="0" max="100" value="100" onchange="go('/fan?state=on&speed='+this.value)">
<div class="row"><button onclick="go('/fan?state=on&speed='+sp.value)">Bật</button><button class="off" onclick="go('/fan?state=off')">Tắt</button></div></div>
<div class="card"><h2>Luật cục bộ <span id="rs" class="pill">-</span></h2><p><small id="rl">-</small></p>
<div class="row"><button onclick="go('/rules?enabled=1')">Bật luật</button><button class="off" onclick="go('/rules?enabled=0')">Tắt luật</button><button class="alt" onclick="go('/rules?release=1')">Trả quyền</button></div></div>
</div><script>
const $=i=>document.getElementById(i);
function pill(e,on){e.textContent=on?'ON':'OFF';e.className='pill'+(on?' on':'')}
function show(s){const p=s.espnow_peer||{};
$('t').textContent=p.temperature_c!=null?p.temperature_c.toFixed(1)+' °C':'-';
$('h').textContent=p.humidity_pct!=null?p.humidity_pct.toFixed(0)+' %':'-';
$('l').textContent=p.age_ms>=0?p.light_raw:'-';$('m').textContent=p.age_ms>=0?(p.motion?'Có':'Không'):'-';
$('age').textContent=p.age_ms>=0?(p.age_ms/1000).toFixed(1)+' s':'chưa có';
pill($('ls'),s.light.state=='on');pill($('fs'),s.fan.state=='on');
const r=s.local_rules;pill($('rs'),r.enabled);$('rl').textContent='Đã kích '+r.fired+' lần, gần nhất: '+r.last_rule;
$('ver').textContent='v'+s.firmware;const o=s.ota||{};$('ota').hidden=!o.installed_via_coreiot_ota;
$('meta').textContent=s.device_id+' · '+s.firmware+(o.running_slot?' · slot '+o.running_slot:'')+' · '+s.ip+' · MQTT '+(s.mqtt_connected?'online':'offline')+' · uptime '+s.uptime_s+' s';$('err').textContent=''}
async function go(u){try{const r=await fetch(u);show(await r.json())}catch(e){$('err').textContent='Mất kết nối tới board'}}
go('/status');setInterval(()=>go('/status'),2000);
</script></body></html>)HTML";

static void httpIndex() { g_http.send_P(200, "text/html; charset=utf-8", kIndexHtml); }

// ---- /pin: drive one GPIO for a bounded time, for bring-up only -----------
//
// Working out which connector a module is actually plugged into is otherwise a
// matter of reading silkscreen with a torch, or rebuilding the firmware once
// per guess. This drives a single pin HIGH for a bounded time and releases it
// again, so a fan, relay or LED can be *located* by watching the bench rather
// than by guessing. It is deliberately narrow:
//
//   * only pins this board actually brings out to a header or Grove port;
//   * never the SPI flash / PSRAM bus, the USB data pins or a boot strap;
//   * never a pin already owned by an LEDC channel -- digitalWrite would fight
//     the peripheral there, so /light covers D2-D4 and /fan covers D6.
//
// The pin goes back to INPUT afterwards: a probe must not leave an output
// latched against whatever turned out to be plugged in.
static bool pinIsProbeable(int gpio) {
  if (gpio < 0 || gpio > 48) return false;

#if HP_BOARD == HP_BOARD_ESP32
  if (gpio >= 6 && gpio <= 11) return false;   // SPI flash
  if (gpio == 0) return false;                 // boot strap
#else
  // ESP32-S3: 26-32 is the SPI flash bus and 33-37 the octal PSRAM bus on the
  // 16 MB modules these boards carry; 19/20 are USB D-/D+, which is the only
  // serial link on a board with no UART bridge. GPIO0 and GPIO46 are straps.
  if (gpio >= 26 && gpio <= 37) return false;
  if (gpio == 19 || gpio == 20) return false;
  if (gpio == 0 || gpio == 46) return false;
#endif

  // Never a pin this build already drives: digitalWrite would fight LEDC or
  // the I2C peripheral, and the result would be a misleading probe rather than
  // a clean one. Each of those pins has its own endpoint instead.
  if (gpio == HP_PIN_FAN_PWM) return false;             // /fan
#if HP_FAN_HAS_DIRECTION
  if (gpio == HP_PIN_FAN_DIR) return false;
#endif
#if HP_LED_MODE == HP_LED_MODE_PWM
  if (gpio == HP_PIN_LED_R || gpio == HP_PIN_LED_G || gpio == HP_PIN_LED_B) {
    return false;                                       // /light
  }
#else
  if (gpio == HP_PIN_WS2812) return false;              // /light
#endif
  if (gpio == HP_PIN_I2C_SDA || gpio == HP_PIN_I2C_SCL) return false;
#if HP_STATUS_LED_ENABLED
  if (gpio == HP_PIN_STATUS_LED) return false;
#endif
  return true;
}

static void httpPin() {
  if (!g_http.hasArg("gpio")) {
    g_http.send(400, "application/json", "{\"error\":\"gpio=<n> required\"}");
    return;
  }
  const int gpio = g_http.arg("gpio").toInt();
  if (!pinIsProbeable(gpio)) {
    g_http.send(400, "application/json",
                "{\"error\":\"gpio is not probeable on this board -- it is a bus, a "
                "strap, or already driven by LEDC; use /light for D2-D4 and /fan for D6\"}");
    return;
  }
  const int ms = constrain(g_http.hasArg("ms") ? g_http.arg("ms").toInt() : 2000, 50, 10000);

  pinMode(gpio, OUTPUT);
  digitalWrite(gpio, HIGH);
  delay(ms);
  digitalWrite(gpio, LOW);
  pinMode(gpio, INPUT);

  char out[96];
  snprintf(out, sizeof(out), "{\"gpio\":%d,\"driven_ms\":%d,\"released\":true}", gpio, ms);
  g_http.send(200, "application/json", out);
}

// A single place to confirm the wiring before trusting anything else.
static void httpSelfTest() {
  JsonDocument doc;
  JsonArray steps = doc["steps"].to<JsonArray>();

  auto step = [&](const char* name, bool ok, const char* detail) {
    JsonObject s = steps.add<JsonObject>();
    s["check"] = name;
    s["ok"] = ok;
    if (detail) s["detail"] = detail;
  };

  step("i2c_lcd", g_lcd.available(), g_lcd.available() ? nullptr : "no PCF8574 found");
  step("wifi", g_net.wifiConnected(), nullptr);
  step("mqtt", g_net.connected(), nullptr);
  step("espnow_peer", g_peerLastMs != 0 && (millis() - g_peerLastMs) < 15000,
       "a sensor node must be powered and in range");

  // Cycle the outputs so a human can see whether the wiring is right. This is
  // the only check that cannot be automated -- the point is the eyes in the room.
  const LightState savedLight = g_light;
  const FanState savedFan = g_fan;
  const uint8_t colours[3][3] = {{255, 0, 0}, {0, 255, 0}, {0, 0, 255}};
  for (const auto& c : colours) {
    g_light.on = true;
    g_light.r = c[0]; g_light.g = c[1]; g_light.b = c[2];
    applyLight();
    delay(400);
  }
  g_light = savedLight;
  applyLight();
  step("rgb_cycle", true, "red, green then blue were driven -- confirm by eye");

  g_fan.on = true;
  g_fan.speed = 60;
  applyFan();
  delay(800);
  g_fan = savedFan;
  applyFan();
  step("fan_pulse", true, "fan driven at 60% for 800 ms -- confirm by ear");

  doc["note"] = "visual checks report ok because they ran, not because they passed";
  String out;
  serializeJson(doc, out);
  g_http.send(200, "application/json", out);
}

// ------------------------------------------------------------------ tasks --
// The four sensor readings, as the sensor node sends them over ESP-NOW, laid
// out for a 16x2 display:
//
//   T:27.2C H:56.6%
//   L:703  Move:Yes
//
// A reading the sensor did not deliver shows as "--", never as 0, the same
// rule the dashboard follows. With no ESP-NOW frame for 15 s the second line
// says so, rather than freezing on old numbers.
static void drawSensorScreen(uint32_t now) {
  char l1[17], l2[17];
  const float t = g_peerTempC, h = g_peerHumidity;
  const int light = g_peerLightRaw;
  const bool fresh = g_peerLastMs != 0 && (now - g_peerLastMs) < 15000;

  if (!fresh) {
    snprintf(l1, sizeof(l1), "HomePilot");
    snprintf(l2, sizeof(l2), g_peerLastMs == 0 ? "waiting sensor" : "sensor offline");
  } else {
    char ts[8], hs[8], ls[6];
    if (isnan(t)) snprintf(ts, sizeof(ts), "--"); else snprintf(ts, sizeof(ts), "%.1f", t);
    if (isnan(h)) snprintf(hs, sizeof(hs), "--"); else snprintf(hs, sizeof(hs), "%.1f", h);
    if (light < 0) snprintf(ls, sizeof(ls), "--"); else snprintf(ls, sizeof(ls), "%d", light);
    snprintf(l1, sizeof(l1), "T:%sC H:%s%%", ts, hs);
    snprintf(l2, sizeof(l2), "L:%-4s Move:%s", ls, g_peerMotion ? "Yes" : "No");
  }
  g_lcd.printLine(0, l1);
  g_lcd.printLine(1, l2);
}

static void task_actuator(void* arg) {
  (void)arg;
  uint32_t lastLcd = 0;
  uint32_t lastProbe = 0;
  for (;;) {
    const uint32_t now = millis();

    // A display plugged in after boot starts working without a reset.
    if (!g_lcd.available() && now - lastProbe > 5000) {
      lastProbe = now;
      if (g_lcd.begin(/*verbose=*/false)) {
        Serial.println("[lcd] display found -- showing sensor readings");
        g_lcdDirty = true;
      }
    }

    // Redraw once a second, or at once after a set_lcd. The LCD is slow (each
    // character is several I2C transactions), so it stays out of the command
    // path, and only this task ever writes to it.
    if (g_lcd.available() && (g_lcdDirty || now - lastLcd > 1000)) {
      lastLcd = now;
      g_lcdDirty = false;
      if ((int32_t)(g_lcdMessageUntil - now) > 0) {
        refreshLcd();  // a set_lcd message is still up
      } else {
        drawSensorScreen(now);
      }
    }
    vTaskDelay(pdMS_TO_TICKS(100));
  }
}

static void task_mqtt(void* arg) {
  (void)arg;
  bool announced = false;
  for (;;) {
    const bool up = g_net.loop();
    if (up && !announced) {
      announced = true;
    } else if (!up) {
      announced = false;
    }
    // State changed by a rule or the web page. Left pending while offline:
    // publishOnline() sends the current state on reconnect anyway.
    if (up && g_statePending) {
      g_statePending = false;
      publishState();
    }
#if HP_STATUS_LED_ENABLED
    digitalWrite(HP_PIN_STATUS_LED, up ? HIGH : ((millis() / 500) % 2));
#endif
    vTaskDelay(pdMS_TO_TICKS(10));
  }
}

static void task_http(void* arg) {
  (void)arg;
  for (;;) {
    g_http.handleClient();
    vTaskDelay(pdMS_TO_TICKS(10));
  }
}

// ------------------------------------------------------------ local rules --
// Woken by every SensorFrame (so a motion edge is acted on within a radio round
// trip), and at least once a second so the idle-off timer still runs when the
// sensor goes quiet. Four rules, in two pairs:
//
//   R1 motion + dark            -> light on    (unless a person holds it)
//   R2 no motion for IDLE_MS    -> light off   (only if R1 or an automation turned it on)
//   R3 temperature > HOT_C      -> fan on      (unless a person holds it)
//   R4 temperature < COOL_C     -> fan off     (only if R3 or an automation turned it on)
//
// The gap between HOT_C and COOL_C is hysteresis: a room sitting at 30.0 C
// would otherwise flick the fan on and off with every DHT20 read.

static bool heldByCommand(const Ownership& o, uint32_t now) {
  return (o.owner == OWNER_REMOTE || o.owner == OWNER_HTTP) &&
         (now - o.sinceMs) < HP_RULE_MANUAL_HOLD_MS;
}

// A command hold that has run out returns the actuator to nobody, so the rules
// may act on it again. The actuator keeps its state: an expired hold is not a
// reason to switch anything off.
static void expireHold(Ownership& o, const char* what, uint32_t now) {
  if ((o.owner == OWNER_REMOTE || o.owner == OWNER_HTTP) &&
      (now - o.sinceMs) >= HP_RULE_MANUAL_HOLD_MS) {
    Serial.printf("[rules] %s command hold expired -- back under local rules\n", what);
    o = {OWNER_NONE, now};
  }
}

static void ruleFired(uint8_t rule, uint32_t now) {
  g_lastRule = rule;
  g_lastRuleMs = now;
  g_rulesFired++;
}

static void task_rules(void* arg) {
  (void)arg;
  for (;;) {
    const uint32_t woken = ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(1000));
    const uint32_t now = millis();

    // Learn the sensor's MAC from its first frame and add it as a unicast
    // peer, so replies get a MAC-layer ack and retries.
    if (g_peerMacPending && !g_peerKnown) {
      g_peerMacPending = false;
      esp_now_peer_info_t peer = {};
      memcpy(peer.peer_addr, g_peerMac, 6);
      peer.channel = 0;  // follow the station channel
      peer.encrypt = false;
      if (esp_now_is_peer_exist(g_peerMac) || esp_now_add_peer(&peer) == ESP_OK) {
        g_peerKnown = true;
        Serial.printf("[espnow] sensor node found at %02X:%02X:%02X:%02X:%02X:%02X\n",
                      g_peerMac[0], g_peerMac[1], g_peerMac[2], g_peerMac[3], g_peerMac[4],
                      g_peerMac[5]);
      } else {
        Serial.println("[espnow] could not add the sensor node as a peer -- no replies");
      }
    }

    const bool active =
        g_rulesEnabled && (HP_LOCAL_RULES_MODE == 2 ||
                           (HP_LOCAL_RULES_MODE == 1 && !g_net.connected()));
    const bool peerFresh = g_peerLastMs != 0 && (now - g_peerLastMs) < HP_RULE_PEER_STALE_MS;
    bool changed = false;

    if (active && peerFresh && xSemaphoreTake(g_stateMutex, pdMS_TO_TICKS(500)) == pdTRUE) {
      expireHold(g_lightOwner, "light", now);
      expireHold(g_fanOwner, "fan", now);

      // Copy the volatile peer fields once, so one evaluation sees one sample.
      const int lightRaw = g_peerLightRaw;
      const bool motion = g_peerMotion;
      const uint32_t lastMotion = g_peerLastMotionMs;
      const float tempC = g_peerTempC;

      // R1 / R2 -- light.
      const bool dark = lightRaw >= 0 && lightRaw < HP_RULE_DARK_RAW;
      if (motion && dark && !g_light.on && !heldByCommand(g_lightOwner, now)) {
        g_light.on = true;
        if (g_light.r == 0 && g_light.g == 0 && g_light.b == 0) {
          g_light.r = g_light.g = g_light.b = 255;
        }
        applyLight();
        g_lightOwner = {OWNER_RULE, now};
        ruleFired(espnow::RULE_MOTION_LIGHT_ON, now);
        Serial.printf("[rules] R1 motion + dark (light_raw=%d < %d) -> light ON\n", lightRaw,
                      HP_RULE_DARK_RAW);
        changed = true;
      } else if (g_light.on && rulesMaySwitchOff(g_lightOwner.owner) && !motion &&
                 (now - lastMotion) >= HP_RULE_LIGHT_IDLE_MS) {
        g_light.on = false;
        applyLight();
        g_lightOwner = {OWNER_NONE, now};
        ruleFired(espnow::RULE_IDLE_LIGHT_OFF, now);
        Serial.printf("[rules] R2 no motion for %u s -> light OFF\n",
                      (unsigned)(HP_RULE_LIGHT_IDLE_MS / 1000));
        changed = true;
      }

      // R3 / R4 -- fan. An absent temperature (faulted DHT20) decides nothing.
      if (!isnan(tempC)) {
        if (tempC > HP_RULE_HOT_C && !g_fan.on && !heldByCommand(g_fanOwner, now)) {
          g_fan.on = true;
          g_fan.speed = 100;
          applyFan();
          g_fanOwner = {OWNER_RULE, now};
          ruleFired(espnow::RULE_HOT_FAN_ON, now);
          Serial.printf("[rules] R3 %.1f C > %.1f C -> fan ON\n", tempC, (double)HP_RULE_HOT_C);
          changed = true;
        } else if (g_fan.on && rulesMaySwitchOff(g_fanOwner.owner) && tempC < HP_RULE_COOL_C) {
          g_fan.on = false;
          g_fan.speed = 0;
          applyFan();
          g_fanOwner = {OWNER_NONE, now};
          ruleFired(espnow::RULE_COOL_FAN_OFF, now);
          Serial.printf("[rules] R4 %.1f C < %.1f C -> fan OFF\n", tempC,
                        (double)HP_RULE_COOL_C);
          changed = true;
        }
      }
      xSemaphoreGive(g_stateMutex);
    }

    if (changed) g_statePending = true;  // task_mqtt tells the gateway
    // Reply to every sensor frame and to every change, not to the 1 s timeout
    // ticks: a reply is what the sensor times the round trip against.
    if (woken > 0 || changed) sendStateToSensor();
  }
}

// -------------------------------------------------------------------- setup --
void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println();
  Serial.printf("HomePilot controller node %s\n", FIRMWARE_VERSION);
  Serial.printf("device_id    : %s\n", g_deviceId.c_str());
  Serial.printf("board profile: HP_BOARD=%d, LED mode=%d, fan speed control=%d\n", HP_BOARD,
                HP_LED_MODE, HP_FAN_HAS_SPEED_CONTROL);
  Serial.printf("pins         : LED r=%d g=%d b=%d  fan=%d  SDA=%d SCL=%d\n", HP_PIN_LED_R,
                HP_PIN_LED_G, HP_PIN_LED_B, HP_PIN_FAN_PWM, HP_PIN_I2C_SDA, HP_PIN_I2C_SCL);
  Serial.println("THE FAN PIN MUST DRIVE A MOTOR DRIVER INPUT, NEVER THE MOTOR.");
  Serial.println("VERIFY THESE PINS against your board before connecting anything.");

#if HP_STATUS_LED_ENABLED
  pinMode(HP_PIN_STATUS_LED, OUTPUT);
#endif

  g_stateMutex = xSemaphoreCreateMutex();
  configASSERT(g_stateMutex != nullptr);

#if HP_LED_MODE == HP_LED_MODE_PWM
  pwmAttach(HP_PIN_LED_R, HP_LEDC_CH_LED_R, HP_PWM_FREQ_HZ, HP_PWM_RESOLUTION_BITS);
  pwmAttach(HP_PIN_LED_G, HP_LEDC_CH_LED_G, HP_PWM_FREQ_HZ, HP_PWM_RESOLUTION_BITS);
  pwmAttach(HP_PIN_LED_B, HP_LEDC_CH_LED_B, HP_PWM_FREQ_HZ, HP_PWM_RESOLUTION_BITS);
#endif

#if HP_FAN_HAS_SPEED_CONTROL
  g_fanPwmAttached =
      pwmAttach(HP_PIN_FAN_PWM, HP_LEDC_CH_FAN, HP_PWM_FREQ_HZ, HP_PWM_RESOLUTION_BITS);
  if (!g_fanPwmAttached) {
    Serial.printf("[fan] LEDC refused GPIO%d -- falling back to on/off\n", HP_PIN_FAN_PWM);
    pinMode(HP_PIN_FAN_PWM, OUTPUT);
  }
#else
  pinMode(HP_PIN_FAN_PWM, OUTPUT);
#endif
#if HP_FAN_HAS_DIRECTION && defined(HP_PIN_FAN_DIR)
  pinMode(HP_PIN_FAN_DIR, OUTPUT);
  digitalWrite(HP_PIN_FAN_DIR, HIGH);  // one direction only; a fan never reverses
#endif

  applyLight();
  applyFan();

#if defined(HP_OTA_MINOR) && HP_OTA_MINOR >= 1
  // 1.1 and later: the light shows purple for two seconds at boot, so the
  // reboot after an OTA update is visibly the new image starting. 1.0 has no
  // flash, and nothing else differs between the two images.
  {
    const LightState saved = g_light;
    g_light.on = true;
    g_light.r = 160; g_light.g = 0; g_light.b = 255;
    g_light.brightness = 100;
    applyLight();
    Serial.printf("[ota] firmware %s: purple boot flash\n", FIRMWARE_VERSION);
    delay(2000);
    g_light = saved;
    applyLight();
  }
#endif

  Wire.begin(HP_PIN_I2C_SDA, HP_PIN_I2C_SCL);
  Wire.setClock(100000);
  if (g_lcd.begin()) {
    refreshLcd();
  }

  g_net.addSubscription(String(TOPIC_DEVICE_COMMAND));   // broadcast
  g_net.addSubscription(commandTopic(g_deviceId));       // targeted
  g_net.begin(onMqttMessage);
  g_net.setOnConnect(publishOnline);

  if (esp_now_init() == ESP_OK) {
    esp_now_register_recv_cb(onEspNowRecv);
    esp_now_register_send_cb(onEspNowSent);
    uint8_t mac[6];
    esp_wifi_get_mac(WIFI_IF_STA, mac);
    Serial.printf("[espnow] this node's MAC: %02X:%02X:%02X:%02X:%02X:%02X\n", mac[0],
                  mac[1], mac[2], mac[3], mac[4], mac[5]);
    Serial.println("[espnow] the sensor node finds this MAC by itself from the first reply");
  } else {
    Serial.println("[espnow] init failed -- MQTT still works, local rules do not");
  }
  Serial.printf("[rules] mode=%d dark<%d hot>%.1fC cool<%.1fC idle=%us hold=%us\n",
                HP_LOCAL_RULES_MODE, HP_RULE_DARK_RAW, (double)HP_RULE_HOT_C,
                (double)HP_RULE_COOL_C, (unsigned)(HP_RULE_LIGHT_IDLE_MS / 1000),
                (unsigned)(HP_RULE_MANUAL_HOLD_MS / 1000));

  g_http.on("/", httpIndex);
  g_http.on("/status", httpStatus);
  g_http.on("/light", httpLight);
  g_http.on("/fan", httpFan);
  g_http.on("/selftest", httpSelfTest);
  g_http.on("/pin", httpPin);
  g_http.on("/rules", httpRules);
  g_http.onNotFound([]() {
    g_http.send(404, "application/json",
                "{\"error\":\"not found\",\"routes\":[\"/status\",\"/light\",\"/fan\",\"/rules\",\"/selftest\",\"/pin\"]}");
  });
  g_http.begin();

#ifdef HP_OTA_MINOR
  ota::start();
#endif
  xTaskCreatePinnedToCore(task_actuator, "actuator", 4096, nullptr, 3, nullptr, 1);
  // Priority 3, above HTTP: the motion rule is the reaction a person waits on.
  xTaskCreatePinnedToCore(task_rules, "rules", 4096, nullptr, 3, &g_rulesTask, 1);
  xTaskCreatePinnedToCore(task_http, "http", 6144, nullptr, 1, nullptr, 1);
  xTaskCreatePinnedToCore(task_mqtt, "mqtt", 8192, nullptr, 2, nullptr, 0);
}

void loop() { vTaskDelay(pdMS_TO_TICKS(1000)); }
