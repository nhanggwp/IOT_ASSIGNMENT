// LEDC (hardware PWM) across Arduino-ESP32 core versions.
//
// The core changed this API in 3.0: ledcSetup(channel, freq, bits) +
// ledcAttachPin(pin, channel) became ledcAttach(pin, freq, bits), and
// ledcWrite now takes the pin rather than the channel -- the core allocates
// channels itself. Both spellings appear throughout the ESP32 tutorials and
// course material, so this shim keeps one call site working on either, rather
// than pinning the project to a core version.
#pragma once

#include <Arduino.h>

#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
#define HP_LEDC_PIN_API 1
#else
#define HP_LEDC_PIN_API 0
#endif

namespace homepilot {

// `channel` is ignored on core 3.x, where the core assigns one. It is kept in
// the signature so the call sites document which peripheral owns which channel
// on 2.x, where a collision silently breaks one of them.
inline bool pwmAttach(uint8_t pin, uint8_t channel, uint32_t freqHz, uint8_t resolutionBits) {
#if HP_LEDC_PIN_API
  (void)channel;
  return ledcAttach(pin, freqHz, resolutionBits);
#else
  ledcSetup(channel, freqHz, resolutionBits);
  ledcAttachPin(pin, channel);
  return true;
#endif
}

inline void pwmWrite(uint8_t pin, uint8_t channel, uint32_t duty) {
#if HP_LEDC_PIN_API
  (void)channel;
  ledcWrite(pin, duty);
#else
  (void)pin;
  ledcWrite(channel, duty);
#endif
}

}  // namespace homepilot
