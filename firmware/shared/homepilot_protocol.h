// HomePilot MQTT contract, mirrored for the firmware.
//
// This is the C++ counterpart of contracts/homepilot_contracts/topics.py and
// models.py. The gateway, the virtual ESP32 simulator and this firmware all
// speak the same wire format, which is what lets MOCK_MODE=true and
// MOCK_MODE=false exercise identical backend logic.
//
// KEEP IN SYNC WITH contracts/homepilot_contracts/. The Python side is the
// source of truth; tests/test_contracts.py pins its behaviour. If you change a
// topic or a field name there, change it here too.
#pragma once

#include <Arduino.h>

namespace homepilot {

// --------------------------------------------------------------- versions --
// Bumped when the payload shape changes in a way a peer must notice.
constexpr const char* SCHEMA_TELEMETRY = "homepilot.telemetry.v1";
constexpr const char* SCHEMA_COMMAND   = "homepilot.command.v1";
constexpr const char* SCHEMA_ACK       = "homepilot.ack.v1";
constexpr const char* SCHEMA_STATE     = "homepilot.state.v1";
constexpr const char* SCHEMA_STATUS    = "homepilot.status.v1";

// ----------------------------------------------------------------- topics --
constexpr const char* ROOT = "homepilot";

constexpr const char* TOPIC_SENSOR_TELEMETRY = "homepilot/sensors/telemetry";
constexpr const char* TOPIC_DEVICE_COMMAND   = "homepilot/devices/command";
constexpr const char* TOPIC_DEVICE_STATE     = "homepilot/devices/state";
constexpr const char* TOPIC_DEVICE_ACK       = "homepilot/devices/ack";
constexpr const char* TOPIC_DEVICE_STATUS    = "homepilot/devices/status";
constexpr const char* TOPIC_GATEWAY_STATUS   = "homepilot/gateway/status";

// Targeted topics. Built at runtime because they embed the device id.
inline String telemetryTopic(const String& deviceId) {
  return String("homepilot/sensors/") + deviceId + "/telemetry";
}
inline String commandTopic(const String& deviceId) {
  return String("homepilot/devices/") + deviceId + "/command";
}
inline String stateTopic(const String& deviceId) {
  return String("homepilot/devices/") + deviceId + "/state";
}
inline String ackTopic(const String& deviceId) {
  return String("homepilot/devices/") + deviceId + "/ack";
}
// Published retained, and registered as the MQTT last will so an ungraceful
// power loss still marks the device offline for the gateway.
inline String statusTopic(const String& deviceId) {
  return String("homepilot/devices/") + deviceId + "/status";
}

// ---------------------------------------------------------------- actions --
constexpr const char* ACTION_SET_LIGHT     = "set_light";
constexpr const char* ACTION_SET_FAN       = "set_fan";
constexpr const char* ACTION_SET_LCD       = "set_lcd";
constexpr const char* ACTION_REQUEST_STATE = "request_state";
constexpr const char* ACTION_IDENTIFY      = "identify";
constexpr const char* ACTION_REBOOT        = "reboot";

// ------------------------------------------------------------ ack results --
// Mirrors AckStatus in models.py. "duplicate" is distinct from "applied" on
// purpose: the gateway counts it as success (the command did take effect, just
// earlier) without the device acting twice.
constexpr const char* ACK_APPLIED   = "applied";
constexpr const char* ACK_ACCEPTED  = "accepted";
constexpr const char* ACK_REJECTED  = "rejected";
constexpr const char* ACK_DUPLICATE = "duplicate";
constexpr const char* ACK_ERROR     = "error";

constexpr const char* ORIGIN_DEVICE = "device";

// ------------------------------------------------------------------ roles --
constexpr const char* ROLE_SENSOR     = "sensor_node";
constexpr const char* ROLE_CONTROLLER = "controller_node";

constexpr const char* MODE_REAL = "real";

// ----------------------------------------------------------------- health --
constexpr const char* HEALTH_OK      = "ok";
constexpr const char* HEALTH_STALE   = "stale";
constexpr const char* HEALTH_FAULT   = "fault";
constexpr const char* HEALTH_MISSING = "absent";

// QoS 1 everywhere: a dropped command or a lost ack is a user-visible bug,
// and QoS 2's extra round trip buys nothing we need given commands carry
// their own id and are de-duplicated on arrival.
constexpr uint8_t QOS = 1;

}  // namespace homepilot
