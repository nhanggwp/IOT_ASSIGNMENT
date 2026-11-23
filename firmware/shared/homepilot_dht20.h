// DHT20 (AHT20-class) temperature and humidity sensor over I2C.
//
// Written out rather than pulled from a library because the error handling is
// the interesting part: the anomaly detector downstream is supposed to catch a
// *stuck* sensor, which means this driver must never paper over a failed read
// by returning the previous value. A failed read returns false and the caller
// reports the sensor as faulty, rather than republishing a stale number that
// would look like perfectly healthy data.
//
// Protocol (Aosong DHT20 datasheet):
//   - address 0x38
//   - status byte: bit 3 = calibrated, bit 7 = busy
//   - trigger measurement: 0xAC 0x33 0x00, then wait >=80 ms
//   - read 7 bytes: status, hum[19:12], hum[11:4], hum[3:0]|temp[19:16],
//                   temp[15:8], temp[7:0], CRC8
//   - humidity    = raw / 2^20 * 100 %
//   - temperature = raw / 2^20 * 200 - 50 degC
#pragma once

#include <Arduino.h>
#include <Wire.h>

#include "homepilot_board.h"

namespace homepilot {

class DHT20 {
 public:
  struct Reading {
    float temperatureC = NAN;
    float humidityPct = NAN;
    bool valid = false;
    const char* error = nullptr;
  };

  explicit DHT20(TwoWire& bus = Wire, uint8_t address = HP_I2C_ADDR_DHT20)
      : bus_(bus), addr_(address) {}

  // Returns false when the sensor is absent or uncalibrated. Safe to retry.
  bool begin() {
    delay(100);  // datasheet: >=100 ms after power-on before the first command
    if (!present()) {
      lastError_ = "no I2C device at the DHT20 address";
      return false;
    }
    uint8_t status = 0;
    if (!readStatus(status)) {
      lastError_ = "could not read the status register";
      return false;
    }
    if ((status & 0x08) == 0) {
      // Not calibrated: the datasheet's init sequence has not run. This
      // happens on a fresh part or after a brown-out.
      if (!initRegisters()) {
        lastError_ = "calibration sequence failed";
        return false;
      }
    }
    lastError_ = nullptr;
    return true;
  }

  bool present() {
    bus_.beginTransmission(addr_);
    return bus_.endTransmission() == 0;
  }

  Reading read() {
    Reading out;

    bus_.beginTransmission(addr_);
    bus_.write(0xAC);
    bus_.write(0x33);
    bus_.write(0x00);
    if (bus_.endTransmission() != 0) {
      out.error = "I2C write failed (check SDA/SCL wiring and pull-ups)";
      lastError_ = out.error;
      return out;
    }

    delay(85);  // datasheet: measurement takes ~80 ms

    uint8_t buf[7] = {0};
    if (bus_.requestFrom(addr_, (uint8_t)7) != 7) {
      out.error = "short I2C read";
      lastError_ = out.error;
      return out;
    }
    for (uint8_t i = 0; i < 7; i++) {
      buf[i] = bus_.read();
    }

    if (buf[0] & 0x80) {
      out.error = "sensor still busy";
      lastError_ = out.error;
      return out;
    }
    if (crc8(buf, 6) != buf[6]) {
      // A CRC failure means the bus is noisy or the wiring is marginal.
      // Reporting it as a fault is far better than publishing a corrupt value.
      out.error = "CRC mismatch (noisy I2C bus or long wires)";
      lastError_ = out.error;
      return out;
    }

    const uint32_t rawHum =
        ((uint32_t)buf[1] << 12) | ((uint32_t)buf[2] << 4) | ((uint32_t)buf[3] >> 4);
    const uint32_t rawTemp =
        (((uint32_t)buf[3] & 0x0F) << 16) | ((uint32_t)buf[4] << 8) | (uint32_t)buf[5];

    out.humidityPct = (float)rawHum * 100.0f / 1048576.0f;
    out.temperatureC = (float)rawTemp * 200.0f / 1048576.0f - 50.0f;

    // An all-zero or all-ones frame passes CRC but means the sensor is not
    // actually measuring -- exactly the "sensor dropout" fault the detector
    // looks for, and worth naming here rather than shipping 0.0 degC upstream.
    if (rawHum == 0 && rawTemp == 0) {
      out.error = "sensor returned an all-zero frame (not measuring)";
      lastError_ = out.error;
      return out;
    }

    out.valid = true;
    lastError_ = nullptr;
    reads_++;
    return out;
  }

  const char* lastError() const { return lastError_; }
  uint32_t successfulReads() const { return reads_; }

 private:
  bool readStatus(uint8_t& status) {
    bus_.beginTransmission(addr_);
    bus_.write(0x71);
    if (bus_.endTransmission() != 0) {
      return false;
    }
    if (bus_.requestFrom(addr_, (uint8_t)1) != 1) {
      return false;
    }
    status = bus_.read();
    return true;
  }

  bool initRegisters() {
    bus_.beginTransmission(addr_);
    bus_.write(0xBE);
    bus_.write(0x08);
    bus_.write(0x00);
    const bool ok = bus_.endTransmission() == 0;
    delay(10);
    return ok;
  }

  // CRC-8, polynomial 0x31, init 0xFF -- as the datasheet specifies.
  static uint8_t crc8(const uint8_t* data, uint8_t len) {
    uint8_t crc = 0xFF;
    for (uint8_t i = 0; i < len; i++) {
      crc ^= data[i];
      for (uint8_t b = 0; b < 8; b++) {
        crc = (crc & 0x80) ? (uint8_t)((crc << 1) ^ 0x31) : (uint8_t)(crc << 1);
      }
    }
    return crc;
  }

  TwoWire& bus_;
  uint8_t addr_;
  const char* lastError_ = nullptr;
  uint32_t reads_ = 0;
};

}  // namespace homepilot
