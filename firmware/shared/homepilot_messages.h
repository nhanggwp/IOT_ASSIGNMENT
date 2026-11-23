// Envelope and payload construction, matching contracts/.../models.py.
//
// The envelope (schema / msg_id / device_id / ts / seq) is on every message so
// the gateway can tell a redelivery from a new sample, order messages that
// arrive out of order, and reject a payload whose shape it does not know.
//
// On `ts`: the gateway treats a device timestamp as advisory. A node has no
// RTC, so until SNTP has run `ts` is milliseconds since boot, which is not a
// wall-clock time at all. The gateway stamps its own receive time for storage
// and uses this field only for ordering within one device's stream. That is
// why a wrong clock here is survivable -- but `seq` must be monotonic.
#pragma once

#include <ArduinoJson.h>
#include <Arduino.h>

#include "homepilot_protocol.h"

namespace homepilot {

// A uuid4-shaped id. esp_random() is the hardware RNG and is seeded by the
// radio, so ids stay distinct across a reboot -- important, because a repeated
// command_id after a reset would be swallowed as a duplicate.
inline String randomId() {
  char buf[33];
  for (uint8_t i = 0; i < 4; i++) {
    sprintf(buf + i * 8, "%08x", (unsigned int)esp_random());
  }
  buf[32] = '\0';
  return String(buf);
}

inline void addEnvelope(JsonDocument& doc, const char* schema, const String& deviceId,
                        uint32_t seq) {
  doc["schema"] = schema;
  doc["msg_id"] = randomId();
  doc["device_id"] = deviceId;
  doc["ts"] = (uint64_t)millis();  // see the note above
  doc["seq"] = seq;
}

struct SensorSample {
  float temperatureC = NAN;
  float humidityPct = NAN;
  int lightRaw = -1;
  float lightLuxEst = NAN;
  int motion = -1;  // -1 = not measured, 0/1 = measured

  const char* tempHealth = HEALTH_OK;
  const char* humidityHealth = HEALTH_OK;
  const char* lightHealth = HEALTH_OK;
  const char* motionHealth = HEALTH_OK;
};

// Only metrics the node actually measured are included: the contract makes
// every reading optional precisely so a half-broken node can report what it
// knows instead of dropping the whole sample or sending a zero that looks real.
inline size_t buildTelemetry(char* out, size_t outLen, const String& deviceId, uint32_t seq,
                             const SensorSample& s, int rssi) {
  JsonDocument doc;
  addEnvelope(doc, SCHEMA_TELEMETRY, deviceId, seq);
  doc["mode"] = MODE_REAL;
  doc["rssi"] = rssi;

  JsonObject r = doc["readings"].to<JsonObject>();
  if (!isnan(s.temperatureC)) r["temperature_c"] = serialized(String(s.temperatureC, 2));
  if (!isnan(s.humidityPct))  r["humidity_pct"]  = serialized(String(s.humidityPct, 2));
  if (s.lightRaw >= 0)        r["light_raw"]     = s.lightRaw;
  if (!isnan(s.lightLuxEst))  r["light_lux_est"] = serialized(String(s.lightLuxEst, 1));
  if (s.motion >= 0)          r["motion"]        = (bool)s.motion;

  JsonObject h = doc["health"].to<JsonObject>();
  h["dht20"] = (strcmp(s.tempHealth, HEALTH_OK) == 0) ? s.humidityHealth : s.tempHealth;
  h["ldr"] = s.lightHealth;
  h["pir"] = s.motionHealth;

  return serializeJson(doc, out, outLen);
}

inline size_t buildAck(char* out, size_t outLen, const String& deviceId, uint32_t seq,
                       const String& commandId, const char* status, const char* error) {
  JsonDocument doc;
  addEnvelope(doc, SCHEMA_ACK, deviceId, seq);
  doc["command_id"] = commandId;
  doc["status"] = status;
  // The contract requires `error` on rejected/error and forbids inventing one
  // otherwise, so the gateway can trust its presence as a signal.
  if (error != nullptr && *error != '\0') {
    doc["error"] = error;
  }
  return serializeJson(doc, out, outLen);
}

struct LightState {
  bool on = false;
  uint8_t r = 0, g = 0, b = 0;
  uint8_t brightness = 100;
};

struct FanState {
  bool on = false;
  uint8_t speed = 0;
  // False when the driver is a relay: the dashboard must not show a speed dial
  // the hardware cannot honour.
  bool speedControllable = true;
};

inline size_t buildState(char* out, size_t outLen, const String& deviceId, uint32_t seq,
                         const LightState& light, const FanState& fan, const char* lcdLine,
                         const char* firmware) {
  JsonDocument doc;
  addEnvelope(doc, SCHEMA_STATE, deviceId, seq);
  doc["mode"] = MODE_REAL;
  doc["firmware"] = firmware;

  JsonObject l = doc["light"].to<JsonObject>();
  l["state"] = light.on ? "on" : "off";
  JsonObject c = l["color"].to<JsonObject>();
  c["r"] = light.r;
  c["g"] = light.g;
  c["b"] = light.b;
  l["brightness"] = light.brightness;

  JsonObject f = doc["fan"].to<JsonObject>();
  f["state"] = fan.on ? "on" : "off";
  f["speed"] = fan.speed;

  if (lcdLine != nullptr) {
    JsonObject lcd = doc["lcd"].to<JsonObject>();
    lcd["line1"] = lcdLine;
  }
  return serializeJson(doc, out, outLen);
}

inline size_t buildStatus(char* out, size_t outLen, const String& deviceId, uint32_t seq,
                          bool online, const char* role, const char* reason, const char* ip,
                          const char* firmware) {
  JsonDocument doc;
  addEnvelope(doc, SCHEMA_STATUS, deviceId, seq);
  doc["online"] = online;
  doc["role"] = role;
  doc["firmware"] = firmware;
  doc["uptime_s"] = (uint32_t)(millis() / 1000);
  if (reason != nullptr && *reason != '\0') doc["reason"] = reason;
  if (ip != nullptr && *ip != '\0') doc["ip"] = ip;
  return serializeJson(doc, out, outLen);
}

// The last will, built at boot before connecting. Its seq is 0 because the
// broker sends it on the node's behalf after the node is already gone.
inline size_t buildLastWill(char* out, size_t outLen, const String& deviceId,
                            const char* role, const char* firmware) {
  return buildStatus(out, outLen, deviceId, 0, false, role, "connection lost", "", firmware);
}

// ------------------------------------------------------------- parsing ----
struct Command {
  bool valid = false;
  const char* error = nullptr;
  String commandId;
  String action;
  JsonDocument doc;  // kept so params stay addressable after parsing

  JsonObjectConst params() const { return doc["params"].as<JsonObjectConst>(); }
};

// Parses and validates the envelope. Expiry is checked by the caller, which
// knows its own clock; see the note in handleCommand().
inline void parseCommand(Command& cmd, const uint8_t* payload, unsigned int len) {
  const DeserializationError err = deserializeJson(cmd.doc, payload, len);
  if (err) {
    cmd.error = "payload is not valid JSON";
    return;
  }
  const char* schema = cmd.doc["schema"] | "";
  if (strcmp(schema, SCHEMA_COMMAND) != 0) {
    cmd.error = "unknown schema";
    return;
  }
  cmd.commandId = (const char*)(cmd.doc["command_id"] | "");
  cmd.action = (const char*)(cmd.doc["action"] | "");
  if (cmd.action.isEmpty()) {
    cmd.error = "missing action";
    return;
  }
  cmd.valid = true;
}

}  // namespace homepilot
