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
  bool begin() {
    if (!probe(addr_)) {
      const uint8_t alt = (addr_ == 0x27) ? 0x3F : 0x27;
      if (probe(alt)) {
        Serial.printf("[lcd] not at 0x%02X, found it at 0x%02X\n", addr_, alt);
        addr_ = alt;
      } else {
        Serial.printf("[lcd] no PCF8574 at 0x%02X or 0x%02X\n", addr_, alt);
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
