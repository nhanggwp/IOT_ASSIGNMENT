"""Shared pytest fixtures.

The integration tests run against a **real MQTT broker**, not a mock. An
in-process ``amqtt`` broker is started on a free port, so the tests exercise
genuine network round-trips -- QoS 1, retained messages, wildcard
subscriptions, Last-Will -- without needing Docker or a system mosquitto.

That matters: most of the subtle behaviour in this system (ack correlation,
retained-state recovery, LWT-driven offline detection) only exists at the
broker boundary, and a stubbed client would test none of it.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

logging.getLogger("amqtt").setLevel(logging.CRITICAL)
logging.getLogger("transitions").setLevel(logging.CRITICAL)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class BrokerHarness:
    """An amqtt broker on its own event loop in a background thread."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.host = "127.0.0.1"
        self._loop: asyncio.AbstractEventLoop | None = None
        self._broker = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        from amqtt.broker import Broker

        config = {
            "listeners": {"default": {"type": "tcp", "bind": f"{self.host}:{self.port}"}},
            "sys_interval": 0,
            "auth": {"allow-anonymous": True},
            "topic-check": {"enabled": False},
        }
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()

        async def _start():
            broker = Broker(config)
            await broker.start()
            return broker

        self._broker = asyncio.run_coroutine_threadsafe(_start(), self._loop).result(30)
        self._wait_accepting()

    def _wait_accepting(self, timeout: float = 10.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with socket.create_connection((self.host, self.port), timeout=1):
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError(f"broker did not start on {self.host}:{self.port}")

    def stop(self) -> None:
        if self._broker is not None and self._loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._broker.shutdown(), self._loop).result(10)
            except Exception:
                pass
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=5)


@pytest.fixture(scope="session")
def mqtt_broker() -> Iterator[BrokerHarness]:
    """A live MQTT broker for the whole test session."""
    harness = BrokerHarness(free_port())
    harness.start()
    yield harness
    harness.stop()


@pytest.fixture
def tmp_db_path(tmp_path: Path) -> Path:
    return tmp_path / "test.db"


@pytest.fixture
async def db(tmp_db_path: Path):
    """A connected, empty database."""
    from homepilot_gateway.db import Database

    database = Database(tmp_db_path)
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
def settings(mqtt_broker: BrokerHarness, tmp_path: Path):
    """Settings pointed at the test broker and a temp database."""
    from homepilot_gateway.config import Settings

    return Settings(
        mock_mode=True,
        mqtt_host=mqtt_broker.host,
        mqtt_port=mqtt_broker.port,
        mqtt_client_id=f"test-gateway-{free_port()}",
        database_path=tmp_path / "homepilot.db",
        stt_upload_dir=tmp_path / "uploads",
        anomaly_enabled=False,      # enabled explicitly by the ML tests
        stt_enabled=False,          # the echo service is injected where needed
        coreiot_enabled=False,
        command_timeout_s=5.0,
        automation_min_retrigger_s=0,
        environment="test",
        log_level="WARNING",
        deepseek_api_key="",        # no network calls from tests
    )


@pytest.fixture
async def app(settings):
    """A fully wired gateway app with its lifespan run (MQTT connected)."""
    from homepilot_gateway.main import create_app

    application = create_app(settings)
    async with application.router.lifespan_context(application):
        # Give the broker a moment to deliver retained messages after CONNACK.
        await asyncio.sleep(0.4)
        yield application


@pytest.fixture
async def client(app):
    """An httpx client bound to the running app (no TCP listener needed)."""
    import httpx

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
def virtual_device(mqtt_broker: BrokerHarness):
    """A connected virtual ESP32 on the test broker."""
    from homepilot_sim import VirtualESP32

    device = VirtualESP32(
        device_id="esp32-controller-01",
        mqtt_host=mqtt_broker.host,
        mqtt_port=mqtt_broker.port,
        telemetry_interval_s=0.5,
        seed=1234,
    )
    assert device.connect(timeout_s=15), "virtual device could not reach the test broker"
    time.sleep(0.3)
    yield device
    device.stop()
    try:
        device.disconnect()
    except Exception:
        pass
    _clear_retained(mqtt_broker, device.device_id)


def _clear_retained(broker: BrokerHarness, device_id: str) -> None:
    """Erase a device's retained topics from the shared session broker.

    The broker is session-scoped for speed, and state/status are published
    retained on purpose -- a dashboard connecting late must still learn the
    current state. The cost is that a device from an earlier test is replayed
    to the next test's gateway on CONNACK, which made "no device is connected"
    assertions pass alone and fail in the suite.

    This runs from a throwaway client *after* the device has disconnected,
    because a graceful disconnect publishes a retained ``online: false``
    status on its way out -- clearing before that simply gets overwritten.
    An empty retained payload is how MQTT deletes a retained message.
    """
    import paho.mqtt.client as mqtt
    from paho.mqtt.enums import CallbackAPIVersion

    from homepilot_contracts import topics

    try:
        cleaner = mqtt.Client(CallbackAPIVersion.VERSION2, client_id=f"cleaner-{free_port()}")
        cleaner.connect(broker.host, broker.port, keepalive=10)
        cleaner.loop_start()
        for topic in (
            topics.state_topic(device_id),
            topics.status_topic(device_id),
            topics.GATEWAY_STATUS,
        ):
            cleaner.publish(topic, payload=b"", qos=1, retain=True).wait_for_publish(timeout=2)
        cleaner.loop_stop()
        cleaner.disconnect()
    except Exception:  # pragma: no cover - teardown must never fail a test
        pass


async def wait_for(predicate, *, timeout: float = 8.0, interval: float = 0.05, what: str = "condition"):
    """Poll ``predicate`` until it is truthy, or fail with a useful message.

    Used instead of fixed sleeps so tests are neither flaky on a slow machine
    nor needlessly slow on a fast one.
    """
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        await asyncio.sleep(interval)
    raise AssertionError(f"timed out after {timeout:.1f}s waiting for {what} (last value: {last!r})")
