#!/usr/bin/env python3
"""Watch the sensor node's serial port with only the lines a demo needs.

The sensor node prints a reading every 2 s, an MQTT line every 5 s and its
controller's reply after every frame, which scrolls too fast to point at.
This keeps:

  * the boot banner (firmware, device_id, board profile, pins), so the window
    identifies itself as the Yolo UNO sensor node;
  * every ``[sensors]`` reading;
  * every ``[espnow]`` line, except that a ``controller:`` reply is printed
    only when the light, fan or last rule changes (the RTT is ignored);
  * every ``[net]`` line, which only appears when Wi-Fi or MQTT changes
    state, so stopping the broker shows up as ``mqtt: failed`` while the
    ``[espnow]`` lines carry on;

and drops the 5-second ``[mqtt] telemetry`` lines. ``--all`` prints everything.

``pio device monitor`` refuses to run with its output piped, so this talks to
the port directly. pyserial ships with PlatformIO, hence the interpreter:

    ~/.platformio/penv/bin/python scripts/espnow_watch.py
    ~/.platformio/penv/bin/python scripts/espnow_watch.py --port /dev/cu.usbmodem101 --all

Close any other serial monitor on the port first. Ctrl+C to quit.
"""

from __future__ import annotations

import argparse
import re
import sys

BANNER = re.compile(r"^(HomePilot|device_id|board profile|pins)")
RTT = re.compile(r" rtt=\S+$")


def keep(line: str, last_reply: list[str]) -> bool:
    """True when the demo view should show ``line``."""
    if BANNER.match(line):
        return True
    if "[espnow] controller:" in line:
        state = RTT.sub("", line)
        if state == last_reply[0]:
            return False
        last_reply[0] = state
        return True
    return line.startswith(("[sensors]", "[espnow]", "[net]"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", default="/dev/cu.usbmodem101", help="sensor node serial port")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--all", action="store_true", help="print every line, unfiltered")
    args = parser.parse_args()

    import serial  # pyserial, bundled with PlatformIO's interpreter

    try:
        port = serial.Serial(args.port, args.baud, timeout=0.5)
    except serial.SerialException as exc:
        print(f"cannot open {args.port}: {exc}\nIs another serial monitor still open on it?", file=sys.stderr)
        return 1

    print(f"--- {args.port} @ {args.baud} ({'all lines' if args.all else 'demo filter'}) -- Ctrl+C to quit")
    last_reply = [""]
    buffer = b""
    try:
        while True:
            try:
                buffer += port.read(4096)
            except serial.SerialException:
                # The ESP32-S3's native USB re-enumerates on every reset, so
                # the port vanishes for a second. Wait for it and carry on,
                # which is what lets the boot banner be shown after a reset.
                port.close()
                print("--- board reset or unplugged, waiting for the port...", flush=True)
                port = reopen(serial, args.port, args.baud)
                print("--- reconnected", flush=True)
                buffer = b""
                continue
            while b"\n" in buffer:
                raw, buffer = buffer.split(b"\n", 1)
                line = raw.decode("utf-8", errors="replace").rstrip("\r")
                if args.all or keep(line, last_reply):
                    print(line, flush=True)
    except KeyboardInterrupt:
        return 0
    finally:
        port.close()


def reopen(serial, path: str, baud: int):
    """Block until ``path`` can be opened again, then return the port."""
    import time

    while True:
        time.sleep(0.3)
        try:
            return serial.Serial(path, baud, timeout=0.5)
        except (serial.SerialException, OSError):
            continue


if __name__ == "__main__":
    sys.exit(main())
