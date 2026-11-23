#!/usr/bin/env python3
"""A pure-Python MQTT broker for development, when mosquitto is not installed.

The project's real broker is mosquitto (infrastructure/docker-compose.yml), and
that is what the ESP32 nodes connect to. This script exists for the case where
Docker and a system mosquitto are both unavailable on the development machine:
``amqtt`` is already a test dependency, speaks MQTT 3.1.1 with QoS 1, retained
messages and Last-Will, and is therefore enough to run the gateway plus the
virtual device end to end.

It is NOT a production broker: anonymous access, no TLS, no persistence across
restarts (retained messages live in memory only). Use mosquitto for anything
with real hardware attached.

    python scripts/dev_broker.py [--port 1883] [--host 0.0.0.0]
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys


async def serve(host: str, port: int) -> None:
    from amqtt.broker import Broker

    broker = Broker(
        {
            "listeners": {"default": {"type": "tcp", "bind": f"{host}:{port}"}},
            "sys_interval": 0,
            "auth": {"allow-anonymous": True},
            "topic-check": {"enabled": False},
        }
    )
    await broker.start()
    print(f"dev broker listening on {host}:{port} (anonymous, no TLS)", flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await broker.shutdown()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=1883)
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING)
    for noisy in ("amqtt", "transitions"):
        logging.getLogger(noisy).setLevel(logging.INFO if args.verbose else logging.ERROR)

    try:
        import amqtt  # noqa: F401
    except ImportError:
        print(
            "amqtt is not installed. Either `pip install amqtt` or run the real "
            "broker: docker compose -f infrastructure/docker-compose.yml up mosquitto",
            file=sys.stderr,
        )
        return 1

    try:
        asyncio.run(serve(args.host, args.port))
    except KeyboardInterrupt:
        print("\nbroker stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
