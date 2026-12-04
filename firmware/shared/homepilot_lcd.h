// 16x2 HD44780 LCD behind a PCF8574 I2C backpack.
//
// Written out rather than pulled from a library for one reason that matters:
// every write here is failure-tolerant. The LCD shares the I2C bus with the
// DHT20, and a wedged display must not take the sensor down with it. If the
// backpack does not answer, available() goes false and every later call is a
// cheap no-op -- the node keeps reporting temperature with a blank screen,
// which is the right trade.
//
// Backpack bit order (the common "LCM1602" wiring):
//   P0=RS  P1=RW  P2=EN  P3=backlight  P4..P7 = D4..D7
#pragma once

#include <Arduino.h>
#include <Wire.h>

#include "homepilot_board.h"

namespace homepilot {

class Lcd {
 public:
  explicit Lcd(TwoWire& bus = Wire, uint8_t address = HP_I2C_ADDR_LCD)
      : bus_(bus), addr_(address) {}

  // Tries the configured address, then the other common one. A backpack at
  // 0x3F instead of 0x27 is the single most common "my LCD is dead" cause.
  // `verbose` is false for the periodic re-probe that picks up a display
  // plugged in after boot, so a node without one does not log every 5 s.
  bool begin(bool verbose = true) {
    if (!probe(addr_)) {
      // A PCF8574 backpack can be strapped to any of 0x20-0x27, and the
      // PCF8574A variant to 0x38-0x3F. 0x27 and 0x3F are only the most common;
      // the Yolo:Bit kit's display answers at 0x21. 0x38 is skipped: it is the
      // DHT20's address, and a node carrying both must not mistake one for the
      // other.
      static const uint8_t kCandidates[] = {0x27, 0x3F, 0x20, 0x21, 0x22, 0x23, 0x24,
                                            0x25, 0x26, 0x39, 0x3A, 0x3B, 0x3C, 0x3D, 0x3E};
      uint8_t found = 0;
      for (uint8_t a : kCandidates) {
        if (a != addr_ && probe(a)) { found = a; break; }
      }
      if (found != 0) {
        Serial.printf("[lcd] not at 0x%02X, found it at 0x%02X\n", addr_, found);
        addr_ = found;
      } else {
        if (verbose) Serial.println("[lcd] no PCF8574 backpack at 0x20-0x27 or 0x39-0x3F");
        available_ = false;
        return false;
      }
    }
    available_ = true;

    // HD44780 4-bit init sequence. The delays are from the datasheet; the
    // controller ignores commands sent too early and then displays garbage.
    delay(50);
    write4(0x03); delayMicroseconds(4500);
    write4(0x03); delayMicroseconds(4500);
    write4(0x03); delayMicroseconds(150);
    write4(0x02);               // now in 4-bit mode

    command(0x28);             // 4-bit, 2 lines, 5x8 font
    command(0x0C);             // display on, cursor off, no blink
    command(0x01); delay(2);   // clear
    command(0x06);             // entry mode: left to right
    backlight(true);
    return true;
  }

  bool available() const { return available_; }

  void clear() {
    if (!available_) return;
    command(0x01);
    delay(2);
  }

  void backlight(bool on) {
    if (!available_) return;
    backlight_ = on;
    expanderWrite(0);
  }

  // Row 0 or 1. Longer text is truncated rather than wrapped: wrapping on a
  // 16x2 display produces unreadable output, and the contract already caps
  // lcd text at 16 characters.
  void printLine(uint8_t row, const char* text) {
    if (!available_) return;
    command(row == 0 ? 0x80 : 0xC0);
    uint8_t i = 0;
    for (; i < 16 && text[i] != '\0'; i++) {
      writeChar((uint8_t)text[i]);
    }
    for (; i < 16; i++) {
      writeChar(' ');  // pad, so stale characters do not linger
    }
  }

 private:
  bool probe(uint8_t address) {
    bus_.beginTransmission(address);
    return bus_.endTransmission() == 0;
  }

  void command(uint8_t value) { send(value, 0); }
  void writeChar(uint8_t value) { send(value, 0x01); }  // RS high = data

  void send(uint8_t value, uint8_t mode) {
    write4((value >> 4) & 0x0F, mode);
    write4(value & 0x0F, mode);
  }

  void write4(uint8_t nibble, uint8_t mode = 0) {
    const uint8_t bits = (uint8_t)(nibble << 4) | mode;
    expanderWrite(bits);
    // Pulse EN: the controller latches on the falling edge.
    expanderWrite(bits | 0x04);
    delayMicroseconds(1);
    expanderWrite(bits & ~0x04);
    delayMicroseconds(50);
  }

  void expanderWrite(uint8_t data) {
    bus_.beginTransmission(addr_);
    bus_.write(data | (backlight_ ? 0x08 : 0x00));
    if (bus_.endTransmission() != 0) {
      // Gone mid-session (a knocked wire). Stop talking to it rather than
      // blocking the shared bus on every refresh.
      available_ = false;
      Serial.println("[lcd] stopped responding -- disabling the display");
    }
  }

  TwoWire& bus_;
  uint8_t addr_;
  bool available_ = false;
  bool backlight_ = true;
};

}  // namespace homepilot
