# Hardware wiring

> ## Read this before connecting anything
>
> **Every GPIO number in this project is an unverified placeholder.** No
> hardware existed when the firmware was written. The pins were chosen to be
> plausible and non-conflicting for each board family — they were *not* read
> off a schematic, and they are not a recommendation.
>
> Check each one against your board's silkscreen and datasheet before the
> first flash. Changing them requires no source edit: override in
> `platformio.ini`.
>
> ```ini
> build_flags = -D HP_PIN_LED_R=18 -D HP_PIN_FAN_PWM=17
> ```
>
> The firmware refuses to compile a pin map that lands on a bus that would
> brick the running image (§6).

---

## 1. Which board do you actually have?

The course specifies a **YoloUNO ESP32-S3**. A classic ESP32 devkit looks very
similar, compiles under profile 3, and is a different chip — different ADC
behaviour, different safe pins, no USB-OTG. Read the silkscreen; do not assume.

| `HP_BOARD` | Board | PlatformIO env |
|---|---|---|
| `1` (default) | YoloUNO ESP32-S3 | `yolo_uno_s3` |
| `2` | Generic ESP32-S3 DevKitC | `generic_s3` |
| `3` | Classic ESP32 (WROOM-32) | `esp32dev` |

```bash
cd firmware/sensor_node     && pio run -e yolo_uno_s3
cd firmware/controller_node && pio run -e yolo_uno_s3
```

---

## 2. Placeholder pin map

### Sensor node

| Peripheral | Signal | YoloUNO S3 | Yolo label | Generic S3 | Classic ESP32 |
|---|---|---|---|---|---|
| DHT20 (I²C, addr `0x38`) | SDA | `11` | **A4** | `8` | `21` |
| | SCL | `12` | **A5** | `9` | `22` |
| LDR (light) | analog in | `4` | **A3** | `4` | `34` |
| PIR (motion) | digital in | `6` † | **D3** | `13` | `27` |

† The header default in `homepilot_board.h` is `8` (**D5**); the sensor
node overrides it to `6` (**D3**) in `firmware/sensor_node/platformio.ini`,
which is the port the PIR is plugged into on the assembled board. That `6`
is the only PIR pin confirmed on hardware: with the input pulled down
internally it still reads high, so the sensor is demonstrably driving it.
If you plug the PIR somewhere else, change the `-D HP_PIN_PIR=` line, not
the header.
| Status LED | digital out | `48` | **D13**, `LED_BUILTIN` | `21` | `2` |

### Controller node

| Peripheral | Signal | YoloUNO S3 | Yolo label | Generic S3 | Classic ESP32 |
|---|---|---|---|---|---|
| RGB LED | R | `5` | **D2** | `5` | `25` |
| | G | `6` | **D3** | `6` | `26` |
| | B | `7` | **D4** | `7` | `33` |
| WS2812 (alternative) | data | `45` | **`RGB_LED`**, on-board | `48` | `5` |
| Fan **driver input** | PWM | `9` | **D6** | `15` | `19` |
| | DIR / enable | `10` | **D7** | `16` | `18` |
| LCD 16×2 via PCF8574 | SDA / SCL | same I²C bus as above | **A4 / A5** | same | same |
| Status LED | digital out | `48` | **D13**, `LED_BUILTIN` | `21` | `2` |

The YoloUNO column is not guesswork: every number is a GPIO that OhStem's own
Arduino variant file names, so it reaches a header or a connector. Source, read
from the raw file rather than a rendered page:
`AITT-VN/ohstem_arduino_board` → `ohstem_esp32-3.1.3/variants/yolo_uno/pins_arduino.h`.
`homepilot_board.h` refuses to compile a YoloUNO pin that is not in that file.

What is still **not** verified: which peripheral you actually plug into which
connector, and whether any of this works on a powered board. The table is a
set of defaults on real pins, not a reading of your wiring.

The generic-S3 and classic-ESP32 columns remain unverified placeholders.

Both nodes share the I²C bus pins: the DHT20 sits at `0x38` and the LCD
backpack at `0x27` or `0x3F` (the driver probes both).

---

## 3. Motor safety — the one that damages hardware

> **`HP_PIN_FAN_PWM` drives a motor *driver input*. It must never connect to
> the motor itself.**

An ESP32 GPIO sources roughly 20 mA at 3.3 V. A DC fan draws hundreds of
milliamps and, when it stops, produces an inductive back-EMF spike. Wiring a
motor straight to a GPIO destroys the pin, and usually the chip with it.

Use a driver stage:

```
ESP32 GPIO9  ──► IN1 ┐   (YoloUNO D6)
ESP32 GPIO10 ──► IN2 ├── L298N / DRV8871 / MOSFET module   (YoloUNO D7)
                     │        │
     5–12 V supply ──┘        ├──► fan +
     supply GND ──────────────┴──► fan −
                     │
     ESP32 GND ──────┘   (grounds MUST be tied together)
```

Non-negotiable points:

1. **The driver has its own supply.** Do not power a fan from the ESP32's 3V3
   or from USB 5 V through the board.
2. **Tie the grounds.** The ESP32's GND and the driver's GND must be common,
   or the logic levels mean nothing.
3. **Flyback diode across the motor** if the driver does not already include
   one. Most H-bridge ICs do; a bare MOSFET does not.
4. **A relay is fine for on/off only.** Set
   `-D HP_FAN_HAS_SPEED_CONTROL=0`; the firmware then treats any speed above 0
   as full on and *reports it that way*, rather than claiming a speed the
   hardware cannot deliver.

### RGB LED

A common-cathode LED needs a series resistor per channel (220 Ω is a
reasonable starting point at 3.3 V). Driving the LED straight from a GPIO with
no resistor will overdrive it.

An addressable WS2812 is the alternative: one data pin, its own 5 V supply,
and a common ground. Select it with **`-D HP_LED_MODE=2`** — there is no
`HP_USE_WS2812` flag, despite what this file used to say; the firmware only
ever tested `HP_LED_MODE`, so that build flag did nothing and the LED stayed
in PWM mode.

On a **Yolo UNO you need no wiring at all for this**: the board has an
addressable RGB LED fitted, on `RGB_LED` / GPIO45, which is now the default
for `HP_PIN_WS2812` on this board. `-D HP_LED_MODE=2` alone lights it.

The old default was GPIO48 — which is D13 / `LED_BUILTIN`, the same pin the
status heartbeat drives. Two outputs on one pin: the colour frames and the
blink would have corrupted each other, and the on-board RGB would never have
lit. A `_Static_assert` now refuses that combination at compile time.

### LDR

A voltage divider: LDR from 3V3 to the analog pin, and a fixed resistor
(10 kΩ is typical) from that pin to GND.

**On ESP32-S3 the LDR must be on GPIO 1–10.** Those are ADC1; ADC2 is
unavailable whenever Wi-Fi is active, and the symptom is a reading that is
always 0 with no error anywhere. The firmware asserts this at compile time.

### PIR

Most HC-SR501 modules are 5 V powered with a 3.3 V logic output, which is safe
for an ESP32 input. Check yours — a 5 V output needs a divider. They also have
on-board sensitivity and hold-time potentiometers; the firmware adds its own
5 s hold on top, so set the module's hold to its minimum.

### DHT20

I²C at `0x38`, 3.3 V. Unlike the DHT11/DHT22 it replaces, it is **not** a
one-wire part — there is no data pin to pull up with 10 kΩ. Most breakouts
include the I²C pull-ups; if yours does not, 4.7 kΩ to 3V3 on both SDA and
SCL.

---

## 4. Pins to keep clear

### ESP32-S3

| Pins | Why |
|---|---|
| `26`–`32` | SPI flash / PSRAM bus. Driving these crashes the running image. |
| `19`, `20` | USB D− / D+. Using them kills the USB-CDC console, which on a YoloUNO is how you talk to the board. |
| `0`, `3`, `45`, `46` | Strapping pins; a pull at reset changes boot mode. |
| ADC2 (`11`+) | Unusable while Wi-Fi is up. |

### Classic ESP32

| Pins | Why |
|---|---|
| `6`–`11` | SPI flash bus. |
| `34`–`39` | Input-only; they have no output driver at all. |
| `0`, `2`, `12`, `15` | Strapping pins. |
| ADC2 (`0,2,4,12–15,25–27`) | Unusable while Wi-Fi is up. |

---

## 5. Power

* The ESP32 draws 100–250 mA with Wi-Fi active, peaking higher during
  transmit. A weak USB port or a thin cable causes brownout resets that look
  exactly like firmware crashes.
* Fan and LED strip get their **own** supply. Shared ground, separate rail.
* Add a 100 µF electrolytic across the driver's supply rails if the fan
  starting causes the ESP32 to reset.

---

## 6. The compile-time guards

`firmware/shared/homepilot_board.h` ends in `_Static_assert`s that refuse to
build an unsafe map, each with a message naming the problem:

* no LED, fan, SDA or SCL pin on the S3 flash bus (26–32);
* no LED or fan pin on USB D−/D+ (19/20);
* the LDR on ADC1 only (1–10 on S3);
* no output assigned to an input-only pin (34–39 on classic);
* every pin distinct.

These were verified by deliberately breaking the map three ways and confirming
each assert fired with its message. If a build fails after you edit a pin,
read the assert text — it names the exact problem.

---

## 7. Bring-up order

Do not wire everything and flash once. Each step is in
`docs/HARDWARE_TESTING.md` with its expected output:

1. Bare board — flash, confirm USB serial and Wi-Fi association.
2. I²C scan — confirm `0x38` (DHT20) and the LCD address appear.
3. DHT20 — plausible temperature and humidity.
4. LDR — value changes when you cover it.
5. PIR — triggers on movement, settles when still.
6. LCD — text appears.
7. RGB LED — each channel separately, then mixed.
8. **Fan last**, driver unpowered first, then with its own supply.

Fan last is deliberate: it is the only step that can damage something, and by
then everything else is known good, so a failure has one candidate cause.
