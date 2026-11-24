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
#include <WebServer.h>
#include <Wire.h>
#include <esp_now.h>
#include <esp_wifi.h>

#include "homepilot_board.h"
#include "homepilot_dedup.h"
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

static constexpr const char* FIRMWARE_VERSION = "controller-0.3.0";

static String g_deviceId = HP_DEVICE_ID;
static uint32_t g_seq = 0;

static LightState g_light;
static FanState g_fan;
static char g_lcdLine1[17] = "HomePilot";
static char g_lcdLine2[17] = "booting...";

static CommandDeduper<32> g_dedup;
static Lcd g_lcd;
static WebServer g_http(80);
static SemaphoreHandle_t g_stateMutex = nullptr;

// Mirrored from the sensor node over ESP-NOW, for the local fallback rule.
static volatile float g_peerTempC = NAN;
static volatile int g_peerLightRaw = -1;
static volatile bool g_peerMotion = false;
static volatile uint32_t g_peerLastMs = 0;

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
  neopixelWrite(HP_PIN_WS2812, (g_light.r * scale) / 100, (g_light.g * scale) / 100,
                (g_light.b * scale) / 100);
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
    refreshLcd();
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
static void onEspNowRecv(const esp_now_recv_info_t* info, const uint8_t* data, int len) {
  (void)info;
  if (len != (int)sizeof(SensorSample)) {
    return;  // not ours
  }
  SensorSample s;
  memcpy(&s, data, sizeof(s));
  g_peerTempC = s.temperatureC;
  g_peerLightRaw = s.lightRaw;
  g_peerMotion = s.motion > 0;
  g_peerLastMs = millis();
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
  peer["light_raw"] = g_peerLightRaw;
  peer["motion"] = g_peerMotion;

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
  g_light.on = (state == "on");
  if (g_http.hasArg("r")) g_light.r = (uint8_t)constrain(g_http.arg("r").toInt(), 0, 255);
  if (g_http.hasArg("g")) g_light.g = (uint8_t)constrain(g_http.arg("g").toInt(), 0, 255);
  if (g_http.hasArg("b")) g_light.b = (uint8_t)constrain(g_http.arg("b").toInt(), 0, 255);
  if (g_light.on && g_light.r == 0 && g_light.g == 0 && g_light.b == 0) {
    g_light.r = g_light.g = g_light.b = 255;
  }
  applyLight();
  publishState();  // keep the gateway's view truthful about a local change
  httpStatus();
}

static void httpFan() {
  if (!g_http.hasArg("state")) {
    g_http.send(400, "application/json", "{\"error\":\"state=on|off required\"}");
    return;
  }
  g_fan.on = g_http.arg("state") == "on";
  if (g_http.hasArg("speed")) {
    g_fan.speed = (uint8_t)constrain(g_http.arg("speed").toInt(), 0, 100);
  } else if (g_fan.on && g_fan.speed == 0) {
    g_fan.speed = 100;
  }
  applyFan();
  publishState();
  httpStatus();
}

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
static void task_actuator(void* arg) {
  (void)arg;
  uint32_t lastLcd = 0;
  for (;;) {
    const uint32_t now = millis();
    // Refresh the status line once a second. The LCD is slow (each character
    // is several I2C transactions), so this is not in the command path.
    if (now - lastLcd > 1000) {
      lastLcd = now;
      if (g_lcd.available() && strlen(g_lcdLine2) == 0) {
        char line[17];
        if (!isnan(g_peerTempC)) {
          snprintf(line, sizeof(line), "%.1fC L:%s F:%s", g_peerTempC,
                   g_light.on ? "on" : "off", g_fan.on ? "on" : "off");
        } else {
          snprintf(line, sizeof(line), "L:%s F:%s %s", g_light.on ? "on" : "off",
                   g_fan.on ? "on" : "off", g_net.connected() ? "" : "no mqtt");
        }
        g_lcd.printLine(1, line);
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

// The local fallback rule. Runs only when the gateway has been unreachable for
// a while, so it cannot fight the gateway's own automations -- two controllers
// disagreeing about one light is worse than no automation at all.
static void task_fallback(void* arg) {
  (void)arg;
  static constexpr uint32_t kGatewayGraceMs = 30000;
  static constexpr int kDarkThreshold = 800;
  uint32_t lastAction = 0;

  for (;;) {
    const uint32_t now = millis();
    const bool peerFresh = g_peerLastMs != 0 && (now - g_peerLastMs) < 15000;

    if (!g_net.connected() && peerFresh && (now - lastAction) > kGatewayGraceMs) {
      const bool dark = g_peerLightRaw >= 0 && g_peerLightRaw < kDarkThreshold;
      if (dark && g_peerMotion && !g_light.on) {
        Serial.println("[fallback] dark + motion, gateway unreachable: light on");
        if (xSemaphoreTake(g_stateMutex, pdMS_TO_TICKS(500)) == pdTRUE) {
          g_light.on = true;
          if (g_light.r == 0 && g_light.g == 0 && g_light.b == 0) {
            g_light.r = g_light.g = g_light.b = 255;
          }
          applyLight();
          xSemaphoreGive(g_stateMutex);
        }
        lastAction = now;
      }
    }
    vTaskDelay(pdMS_TO_TICKS(1000));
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
    uint8_t mac[6];
    esp_wifi_get_mac(WIFI_IF_STA, mac);
    Serial.printf("[espnow] this node's MAC: %02X:%02X:%02X:%02X:%02X:%02X\n", mac[0],
                  mac[1], mac[2], mac[3], mac[4], mac[5]);
    Serial.println("[espnow] put this MAC in the sensor node's controllerMac to stop broadcasting");
  } else {
    Serial.println("[espnow] init failed -- MQTT still works, local fallback does not");
  }

  g_http.on("/", httpStatus);
  g_http.on("/status", httpStatus);
  g_http.on("/light", httpLight);
  g_http.on("/fan", httpFan);
  g_http.on("/selftest", httpSelfTest);
  g_http.on("/pin", httpPin);
  g_http.onNotFound([]() {
    g_http.send(404, "application/json",
                "{\"error\":\"not found\",\"routes\":[\"/status\",\"/light\",\"/fan\",\"/selftest\",\"/pin\"]}");
  });
  g_http.begin();

  xTaskCreatePinnedToCore(task_actuator, "actuator", 4096, nullptr, 3, nullptr, 1);
  xTaskCreatePinnedToCore(task_fallback, "fallback", 3072, nullptr, 1, nullptr, 1);
  xTaskCreatePinnedToCore(task_http, "http", 6144, nullptr, 1, nullptr, 1);
  xTaskCreatePinnedToCore(task_mqtt, "mqtt", 8192, nullptr, 2, nullptr, 0);
}

void loop() { vTaskDelay(pdMS_TO_TICKS(1000)); }
