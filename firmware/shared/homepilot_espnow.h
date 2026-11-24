// HomePilot ESP-NOW link between the sensor node and the controller node.
//
// Two frame types, one in each direction:
//
//   sensor -> controller   SensorFrame   every 2 s, and at once on a motion edge
//   controller -> sensor   StateFrame    after every sensor frame it accepts, and
//                                        whenever a local rule moves an actuator
//
// Why a dedicated wire format instead of memcpy'ing SensorSample: that struct
// holds `const char*` health pointers, which are addresses in the *sender's*
// RAM and mean nothing on the receiver, and nothing about its size identified
// it as ours -- any 36-byte ESP-NOW broadcast on the channel would have been
// accepted as sensor data. These frames are packed, carry a magic number, a
// version and a type, and are rejected unless all three and the length match.
//
// Readings travel as fixed-point integers with explicit "absent" sentinels, so
// a dead DHT20 arrives as "no temperature" rather than as NaN bits or a zero
// that the controller's rules would act on.
//
// The StateFrame echoes the seq of the last SensorFrame the controller
// accepted. That is what makes the link measurable from the sensor side: the
// sensor knows when it sent that seq, so it can print a round-trip time and a
// delivery ratio -- the evidence a demo of ESP-NOW actually needs.
#pragma once

#include <Arduino.h>
#include <esp_idf_version.h>
#include <esp_now.h>
#include <math.h>

// ESP-IDF 5.5 changed the send callback's first argument from the peer MAC to a
// wifi_tx_info_t*. Neither node uses that argument, so the shim only has to
// make the signature match whichever core the board environment pulls in.
#if ESP_IDF_VERSION >= ESP_IDF_VERSION_VAL(5, 5, 0)
#define HP_ESPNOW_SEND_CB_ARG const wifi_tx_info_t*
#else
#define HP_ESPNOW_SEND_CB_ARG const uint8_t*
#endif

namespace homepilot {
namespace espnow {

constexpr uint32_t MAGIC = 0x48504E57;  // "HPNW"
constexpr uint8_t VERSION = 1;

enum FrameType : uint8_t {
  FRAME_SENSOR = 1,
  FRAME_STATE = 2,
};

// Why the sensor sent this frame. A motion edge is sent immediately rather than
// on the next 2 s tick, so the controller's motion rule reacts in tens of ms.
enum SendReason : uint8_t {
  REASON_PERIODIC = 0,
  REASON_MOTION = 1,
};

// Which local rule last moved an actuator, so both ends (and /status) can say
// *why* the light came on, not only that it did.
enum RuleId : uint8_t {
  RULE_NONE = 0,
  RULE_MOTION_LIGHT_ON = 1,   // motion + dark -> light on
  RULE_IDLE_LIGHT_OFF = 2,    // no motion for a while -> light the rule lit goes off
  RULE_HOT_FAN_ON = 3,        // temperature above the high threshold -> fan on
  RULE_COOL_FAN_OFF = 4,      // temperature below the low threshold -> fan the rule ran goes off
};

inline const char* ruleName(uint8_t id) {
  switch (id) {
    case RULE_MOTION_LIGHT_ON: return "motion_dark_light_on";
    case RULE_IDLE_LIGHT_OFF:  return "idle_light_off";
    case RULE_HOT_FAN_ON:      return "hot_fan_on";
    case RULE_COOL_FAN_OFF:    return "cool_fan_off";
    default:                   return "none";
  }
}

constexpr int16_t TEMP_ABSENT = INT16_MIN;       // centi-degrees C
constexpr uint16_t HUMIDITY_ABSENT = 0xFFFF;     // centi-percent
constexpr int16_t LIGHT_ABSENT = -1;
constexpr int8_t MOTION_ABSENT = -1;

struct __attribute__((packed)) Header {
  uint32_t magic;
  uint8_t version;
  uint8_t type;
  uint16_t reserved;
  uint32_t seq;
};

struct __attribute__((packed)) SensorFrame {
  Header hdr;
  int16_t tempCenti;
  uint16_t humidityCenti;
  int16_t lightRaw;
  int8_t motion;
  uint8_t reason;
};

struct __attribute__((packed)) StateFrame {
  Header hdr;
  uint32_t ackSeq;      // seq of the last SensorFrame accepted; 0 = none yet
  uint8_t lightOn;
  uint8_t fanOn;
  uint8_t fanSpeed;
  uint8_t lastRule;     // RuleId
  uint8_t rulesEnabled;
  uint8_t lightOwner;   // Owner, see controller
  uint8_t fanOwner;
  uint8_t reserved;
};

static_assert(sizeof(SensorFrame) == 20, "SensorFrame wire size changed");
static_assert(sizeof(StateFrame) == 24, "StateFrame wire size changed");

inline void fillHeader(Header& h, FrameType type, uint32_t seq) {
  h.magic = MAGIC;
  h.version = VERSION;
  h.type = type;
  h.reserved = 0;
  h.seq = seq;
}

// True only for a frame of exactly this type and size from a peer speaking this
// version. Anything else on the channel -- another group's broadcast, a future
// version -- is dropped rather than misread.
inline bool isFrame(const uint8_t* data, int len, FrameType type, size_t size) {
  if (data == nullptr || len != (int)size || size < sizeof(Header)) return false;
  Header h;
  memcpy(&h, data, sizeof(h));
  return h.magic == MAGIC && h.version == VERSION && h.type == type;
}

inline int16_t encodeTemp(float c) {
  if (isnan(c) || c < -300.0f || c > 300.0f) return TEMP_ABSENT;
  return (int16_t)lroundf(c * 100.0f);
}
inline float decodeTemp(int16_t v) { return v == TEMP_ABSENT ? NAN : v / 100.0f; }

inline uint16_t encodeHumidity(float pct) {
  if (isnan(pct) || pct < 0.0f || pct > 100.0f) return HUMIDITY_ABSENT;
  return (uint16_t)lroundf(pct * 100.0f);
}
inline float decodeHumidity(uint16_t v) { return v == HUMIDITY_ABSENT ? NAN : v / 100.0f; }

}  // namespace espnow
}  // namespace homepilot
