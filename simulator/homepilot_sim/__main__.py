"""Run the virtual ESP32 against a real MQTT broker.

    python -m homepilot_sim --scenario hot_room --interval 3

Environment variables (``MQTT_HOST``, ``MQTT_PORT``, ``SIM_DEVICE_ID``,
``SIM_INTERVAL_S``, ``SIM_SCENARIO``) provide the defaults so the same entry
point works unchanged inside Docker Compose.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from types import FrameType

from .device import VirtualESP32
from .scenarios import SCENARIOS, apply

log = logging.getLogger("homepilot.sim")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="homepilot-sim", description="Virtual ESP32 controller node for HomePilot"
    )
    ap.add_argument("--host", default=os.getenv("MQTT_HOST", "localhost"))
    ap.add_argument("--port", type=int, default=int(os.getenv("MQTT_PORT", "1883")))
    ap.add_argument("--username", default=os.getenv("MQTT_USERNAME", ""))
    ap.add_argument("--password", default=os.getenv("MQTT_PASSWORD", ""))
    ap.add_argument("--device-id", default=os.getenv("SIM_DEVICE_ID", "esp32-controller-01"))
    ap.add_argument("--interval", type=float, default=float(os.getenv("SIM_INTERVAL_S", "5")))
    ap.add_argument(
        "--scenario", default=os.getenv("SIM_SCENARIO", "normal"), choices=sorted(SCENARIOS)
    )
    ap.add_argument("--seed", type=int, default=None, help="seed for reproducible telemetry")
    ap.add_argument("--list-scenarios", action="store_true")
    ap.add_argument("--log-level", default=os.getenv("LOG_LEVEL", "INFO"))
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=args.log_level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    if args.list_scenarios:
        for sc in SCENARIOS.values():
            print(f"{sc.name:16s} {sc.description}")
        return 0

    device = VirtualESP32(
        device_id=args.device_id,
        mqtt_host=args.host,
        mqtt_port=args.port,
        mqtt_username=args.username,
        mqtt_password=args.password,
        telemetry_interval_s=args.interval,
        seed=args.seed,
    )
    sc = apply(device, args.scenario)
    log.info("scenario %s: %s", sc.name, sc.description)

    def _shutdown(signum: int, _frame: FrameType | None) -> None:
        log.info("signal %s received, shutting down", signum)
        device.stop()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    if not device.connect(timeout_s=15):
        log.error(
            "could not reach the MQTT broker at %s:%s -- is it running? "
            "(cd infrastructure && docker compose up -d mosquitto)",
            args.host, args.port,
        )
        return 1

    device.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
