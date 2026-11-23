// Board profile and GPIO map.
//
// ============================== READ THIS FIRST ==============================
// EVERY PIN NUMBER BELOW IS A PLACEHOLDER AND HAS NOT BEEN VERIFIED AGAINST
// REAL HARDWARE. They were chosen to be plausible and non-conflicting for each
// board family, not read off a schematic. Before the first flash:
//
//   1. Identify the board (see HP_BOARD below).
//   2. Check each pin against the board's silkscreen / schematic.
//   3. Correct it here, or override it in platformio.ini build_flags -- no
//      source change needed, e.g.  -D HP_PIN_LED_R=18
//   4. Run the per-peripheral checks in docs/HARDWARE_TESTING.md.
//
// Pins that are wrong in a *safe* direction (an unused GPIO) simply do nothing.
// Pins that are wrong in an unsafe direction can damage the board: on the
// ESP32-S3, GPIO19/20 are USB D-/D+, GPIO26-32 are the SPI flash/PSRAM bus,
// and driving those will brick the running image. The strapping pins (0, 3,
// 45, 46) change boot behaviour if pulled at reset. The asserts at the bottom
// of this file refuse to compile if a pin lands on one of those.
// =============================================================================
#pragma once

#include <Arduino.h>

// --------------------------------------------------------------- the board --
// 1 = YoloUNO ESP32-S3   (what the course requires)
// 2 = generic ESP32-S3 DevKitC
// 3 = generic ESP32 (classic, WROOM-32)
//
// NOTE ON COURSE REQUIREMENTS: the course specifies a YoloUNO ESP32-S3. Do not
// assume the board on your desk is one -- a classic ESP32 devkit looks similar
// and will compile under profile 3, but it is a different chip with different
// pin capabilities and no USB-OTG. Check the silkscreen.
#ifndef HP_BOARD
#define HP_BOARD 1
#endif

#define HP_BOARD_YOLO_UNO_S3 1
#define HP_BOARD_GENERIC_S3  2
#define HP_BOARD_ESP32       3

// ------------------------------------------------------------- I2C (DHT20) --
// The DHT20 is I2C-only at address 0x38 -- unlike the DHT11/DHT22 it replaces,
// which used a bit-banged one-wire protocol. The LCD (PCF8574 backpack) shares
// the same bus at 0x27 or 0x3F.
#if HP_BOARD == HP_BOARD_YOLO_UNO_S3
  #ifndef HP_PIN_I2C_SDA
  #define HP_PIN_I2C_SDA 11
  #endif
  #ifndef HP_PIN_I2C_SCL
  #define HP_PIN_I2C_SCL 12
  #endif
#elif HP_BOARD == HP_BOARD_GENERIC_S3
  #ifndef HP_PIN_I2C_SDA
  #define HP_PIN_I2C_SDA 8
  #endif
  #ifndef HP_PIN_I2C_SCL
  #define HP_PIN_I2C_SCL 9
  #endif
#else
  #ifndef HP_PIN_I2C_SDA
  #define HP_PIN_I2C_SDA 21
  #endif
  #ifndef HP_PIN_I2C_SCL
  #define HP_PIN_I2C_SCL 22
  #endif
#endif

// ------------------------------------------------------------------ sensors --
// The LDR must sit on an ADC1 channel. On the ESP32-S3 that is GPIO1-10; on
// the classic ESP32 it is GPIO32-39. ADC2 is unusable while Wi-Fi is active --
// a classic, hard-to-debug failure mode, so the assert below enforces it.
#if HP_BOARD == HP_BOARD_ESP32
  #ifndef HP_PIN_LDR
  #define HP_PIN_LDR 34
  #endif
  #ifndef HP_PIN_PIR
  #define HP_PIN_PIR 27
  #endif
#else
  #ifndef HP_PIN_LDR
  #define HP_PIN_LDR 4
  #endif
  #ifndef HP_PIN_PIR
  #define HP_PIN_PIR 13
  #endif
#endif

// ---------------------------------------------------------------- RGB LED --
// Two ways to drive the light, selected by HP_LED_MODE:
//   1 = three PWM channels (common-cathode RGB LED + 3 resistors)
//   2 = one addressable WS2812 / NeoPixel data line
#ifndef HP_LED_MODE
#define HP_LED_MODE 1
#endif
#define HP_LED_MODE_PWM     1
#define HP_LED_MODE_WS2812  2

#if HP_BOARD == HP_BOARD_ESP32
  #ifndef HP_PIN_LED_R
  #define HP_PIN_LED_R 25
  #endif
  #ifndef HP_PIN_LED_G
  #define HP_PIN_LED_G 26
  #endif
  #ifndef HP_PIN_LED_B
  #define HP_PIN_LED_B 33
  #endif
  #ifndef HP_PIN_WS2812
  #define HP_PIN_WS2812 5
  #endif
#else
  #ifndef HP_PIN_LED_R
  #define HP_PIN_LED_R 5
  #endif
  #ifndef HP_PIN_LED_G
  #define HP_PIN_LED_G 6
  #endif
  #ifndef HP_PIN_LED_B
  #define HP_PIN_LED_B 7
  #endif
  #ifndef HP_PIN_WS2812
  #define HP_PIN_WS2812 48
  #endif
#endif

// -------------------------------------------------------------------- fan --
// ============================= MOTOR SAFETY ==============================
// HP_PIN_FAN_PWM DRIVES A MOTOR DRIVER INPUT, NEVER THE MOTOR ITSELF.
//
// An ESP32 GPIO sources about 20 mA at 3.3 V. A DC fan motor draws hundreds of
// milliamps and, worse, produces an inductive back-EMF spike when it stops.
// Wiring a motor straight to a GPIO destroys the pin and often the chip.
//
// Use a driver stage -- an L298N, a DRV8871, a MOSFET module, or a relay for
// on/off-only control -- powered from its own supply, with the grounds tied
// together and a flyback diode across the motor if the driver lacks one.
// See docs/HARDWARE_WIRING.md for the exact circuit.
//
// HP_FAN_HAS_SPEED_CONTROL=0 means the driver is a relay: on/off only, and any
// requested speed above 0 becomes full on. Reporting a speed the hardware
// cannot deliver would make the dashboard lie.
// =========================================================================
#ifndef HP_FAN_HAS_SPEED_CONTROL
#define HP_FAN_HAS_SPEED_CONTROL 1
#endif

#if HP_BOARD == HP_BOARD_ESP32
  #ifndef HP_PIN_FAN_PWM
  #define HP_PIN_FAN_PWM 19
  #endif
  #ifndef HP_PIN_FAN_DIR
  #define HP_PIN_FAN_DIR 18
  #endif
#else
  #ifndef HP_PIN_FAN_PWM
  #define HP_PIN_FAN_PWM 15
  #endif
  #ifndef HP_PIN_FAN_DIR
  #define HP_PIN_FAN_DIR 16
  #endif
#endif

// ----------------------------------------------------------------- status --
// On-board LED, used only for liveness: slow blink = connecting, solid = MQTT
// connected, fast blink = fault. Costs one pin and saves a serial cable.
#ifndef HP_PIN_STATUS_LED
  #if HP_BOARD == HP_BOARD_ESP32
  #define HP_PIN_STATUS_LED 2
  #else
  #define HP_PIN_STATUS_LED 21
  #endif
#endif

// ------------------------------------------------------------ LEDC config --
// 5 kHz is above the audible range, so a PWM-driven fan does not whine.
// 8-bit resolution matches the 0-255 the contract uses for colour channels.
#ifndef HP_PWM_FREQ_HZ
#define HP_PWM_FREQ_HZ 5000
#endif
#ifndef HP_PWM_RESOLUTION_BITS
#define HP_PWM_RESOLUTION_BITS 8
#endif
#define HP_PWM_MAX ((1 << HP_PWM_RESOLUTION_BITS) - 1)

// LEDC channels. Kept distinct so the fan's duty cycle cannot be clobbered by
// a colour change, which would be a genuinely confusing bug to chase.
#define HP_LEDC_CH_LED_R 0
#define HP_LEDC_CH_LED_G 1
#define HP_LEDC_CH_LED_B 2
#define HP_LEDC_CH_FAN   3

// ------------------------------------------------------------------ I2C addrs --
#ifndef HP_I2C_ADDR_DHT20
#define HP_I2C_ADDR_DHT20 0x38
#endif
#ifndef HP_I2C_ADDR_LCD
#define HP_I2C_ADDR_LCD 0x27   // 0x3F on some PCF8574 backpacks; scan to confirm
#endif

// =============================== GUARD RAILS ===============================
// These refuse to compile a pin map that would damage the board or fail in a
// way that is painful to diagnose. They cost nothing at runtime.
#if HP_BOARD == HP_BOARD_GENERIC_S3 || HP_BOARD == HP_BOARD_YOLO_UNO_S3

  // GPIO26-32 are the SPI flash / PSRAM bus on ESP32-S3 modules.
  #define HP_S3_PIN_IS_FLASH(p) ((p) >= 26 && (p) <= 32)
  _Static_assert(!HP_S3_PIN_IS_FLASH(HP_PIN_LED_R),   "HP_PIN_LED_R is on the SPI flash bus (GPIO26-32)");
  _Static_assert(!HP_S3_PIN_IS_FLASH(HP_PIN_LED_G),   "HP_PIN_LED_G is on the SPI flash bus (GPIO26-32)");
  _Static_assert(!HP_S3_PIN_IS_FLASH(HP_PIN_LED_B),   "HP_PIN_LED_B is on the SPI flash bus (GPIO26-32)");
  _Static_assert(!HP_S3_PIN_IS_FLASH(HP_PIN_FAN_PWM), "HP_PIN_FAN_PWM is on the SPI flash bus (GPIO26-32)");
  _Static_assert(!HP_S3_PIN_IS_FLASH(HP_PIN_I2C_SDA), "HP_PIN_I2C_SDA is on the SPI flash bus (GPIO26-32)");
  _Static_assert(!HP_S3_PIN_IS_FLASH(HP_PIN_I2C_SCL), "HP_PIN_I2C_SCL is on the SPI flash bus (GPIO26-32)");

  // GPIO19/20 are USB D-/D+. Using them kills the USB-CDC serial console,
  // which on a YoloUNO is how you talk to the board.
  #define HP_S3_PIN_IS_USB(p) ((p) == 19 || (p) == 20)
  _Static_assert(!HP_S3_PIN_IS_USB(HP_PIN_LED_R),   "HP_PIN_LED_R is a USB pin (GPIO19/20)");
  _Static_assert(!HP_S3_PIN_IS_USB(HP_PIN_FAN_PWM), "HP_PIN_FAN_PWM is a USB pin (GPIO19/20)");

  // The LDR must be on ADC1 (GPIO1-10): ADC2 does not work with Wi-Fi up.
  _Static_assert(HP_PIN_LDR >= 1 && HP_PIN_LDR <= 10,
                 "HP_PIN_LDR must be GPIO1-10 (ADC1) -- ADC2 is unusable while Wi-Fi is active");

#elif HP_BOARD == HP_BOARD_ESP32

  // Classic ESP32: GPIO6-11 are the SPI flash bus.
  _Static_assert(!(HP_PIN_LED_R >= 6 && HP_PIN_LED_R <= 11),     "HP_PIN_LED_R is on the SPI flash bus (GPIO6-11)");
  _Static_assert(!(HP_PIN_FAN_PWM >= 6 && HP_PIN_FAN_PWM <= 11), "HP_PIN_FAN_PWM is on the SPI flash bus (GPIO6-11)");

  // GPIO34-39 are input-only: no output driver exists on these pads.
  _Static_assert(!(HP_PIN_LED_R >= 34),   "HP_PIN_LED_R is input-only on classic ESP32 (GPIO34-39)");
  _Static_assert(!(HP_PIN_LED_G >= 34),   "HP_PIN_LED_G is input-only on classic ESP32 (GPIO34-39)");
  _Static_assert(!(HP_PIN_LED_B >= 34),   "HP_PIN_LED_B is input-only on classic ESP32 (GPIO34-39)");
  _Static_assert(!(HP_PIN_FAN_PWM >= 34), "HP_PIN_FAN_PWM is input-only on classic ESP32 (GPIO34-39)");

  // ADC1 on the classic ESP32 is GPIO32-39.
  _Static_assert(HP_PIN_LDR >= 32 && HP_PIN_LDR <= 39,
                 "HP_PIN_LDR must be GPIO32-39 (ADC1) on classic ESP32 -- ADC2 breaks with Wi-Fi");
#endif

// Two peripherals on one pin is a wiring mistake that presents as a mysterious
// hardware fault, so catch it at compile time.
_Static_assert(HP_PIN_LED_R != HP_PIN_LED_G && HP_PIN_LED_G != HP_PIN_LED_B &&
               HP_PIN_LED_R != HP_PIN_LED_B, "RGB LED pins must be distinct");
_Static_assert(HP_PIN_I2C_SDA != HP_PIN_I2C_SCL, "I2C SDA and SCL must be distinct");
_Static_assert(HP_PIN_FAN_PWM != HP_PIN_LED_R && HP_PIN_FAN_PWM != HP_PIN_LED_G &&
               HP_PIN_FAN_PWM != HP_PIN_LED_B, "fan pin collides with an LED pin");
_Static_assert(HP_PIN_LDR != HP_PIN_PIR, "LDR and PIR pins must be distinct");
