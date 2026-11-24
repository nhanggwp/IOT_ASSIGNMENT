"""FastAPI application factory and lifespan wiring.

Startup order matters and is deliberate:

1. SQLite -- everything else may want to write an event.
2. Registry, bus -- pure in-memory, no failure modes.
3. Anomaly detector -- optional; a missing model file disables the stage.
4. MQTT -- handlers are attached *before* connecting, so no message that
   arrives during the CONNACK burst (retained state, retained status) is lost.
5. CoreIOT -- optional upstream; failure never blocks local operation.
6. Background tasks -- offline sweep and telemetry pruning.

Every optional dependency degrades instead of aborting: the gateway is useful
without DeepSeek, without PhoWhisper, without CoreIOT and even -- in a reduced
way -- without the broker, and ``/api/system/health`` says exactly which parts
are up.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .api import routes_ai, routes_automation, routes_coreiot, routes_devices, routes_stt
from .api import routes_system, routes_telemetry, ws
from .bus import EventBus
from .config import Settings, get_settings
from .db import Database
from .mqtt.client import MqttBridge
from .registry import DeviceRegistry
from .services.automation import AutomationEngine
from .services.commands import CommandService
from .services.telemetry import TelemetryService

log = logging.getLogger("homepilot.gateway")

VERSION = "0.3.0"

SWEEP_INTERVAL_S = 15.0
PRUNE_INTERVAL_S = 3600.0


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)-28s %(message)s",
        datefmt="%H:%M:%S",
    )
    for noisy in ("httpx", "httpcore", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


async def _build_services(app: FastAPI, settings: Settings) -> None:
    """Create every service and attach it to ``app.state``."""
    settings.ensure_dirs()

    db = Database(settings.database_path)
    await db.connect()
    app.state.db = db

    bus = EventBus()
    registry = DeviceRegistry(offline_after_s=settings.device_offline_after_s)
    app.state.bus = bus
    app.state.registry = registry

    mqtt = MqttBridge(
        host=settings.mqtt_host,
        port=settings.mqtt_port,
        client_id=settings.mqtt_client_id,
        username=settings.mqtt_username,
        password=settings.mqtt_password,
        keepalive=settings.mqtt_keepalive,
        use_tls=settings.mqtt_tls,
    )
    app.state.mqtt = mqtt

    commands = CommandService(
        mqtt=mqtt, registry=registry, db=db, bus=bus,
        default_device_id=settings.controller_device_id,
        timeout_s=settings.command_timeout_s,
    )
    app.state.commands = commands

    automation = AutomationEngine(
        db=db, commands=commands, bus=bus,
        min_retrigger_s=settings.automation_min_retrigger_s,
        enabled=settings.automation_enabled,
    )
    app.state.automation = automation

    # --- optional: anomaly detector ---
    detector = None
    if settings.anomaly_enabled:
        from homepilot_ai.anomaly import AnomalyDetector

        detector = AnomalyDetector(model_path=settings.anomaly_model_path)
        if (
            not detector.ready
            and settings.anomaly_auto_train
            and not settings.anomaly_model_path.exists()
        ):
            # Only when the file is absent: an existing file that failed to
            # load (wrong format, wrong features) is left for a human to look
            # at rather than silently overwritten.
            from homepilot_ai.anomaly.train import train_synthetic_to

            log.info("anomaly: no model yet -- training one on synthetic data")
            try:
                meta = await asyncio.to_thread(train_synthetic_to, settings.anomaly_model_path)
                log.info("anomaly: trained on %s samples -> %s",
                         meta.get("n_samples"), settings.anomaly_model_path)
                detector.load(settings.anomaly_model_path)
            except Exception:
                log.exception("anomaly: automatic training failed")
        if not detector.ready:
            log.warning(
                "anomaly detection enabled but no usable model at %s -- "
                "run `python -m homepilot_ai.anomaly.train` to create one",
                settings.anomaly_model_path,
            )
    app.state.detector = detector

    # --- optional: CoreIOT bridge ---
    coreiot_client = None
    coreiot_bridge = None
    if settings.coreiot_enabled:
        from .coreiot import CoreIotBridge, CoreIotClient

        coreiot_bridge = CoreIotBridge(
            commands=commands, registry=registry, automation=automation
        )
        coreiot_client = CoreIotClient(
            host=settings.coreiot_host,
            port=settings.coreiot_mqtt_port,
            access_token=settings.coreiot_access_token,
            device_name=settings.coreiot_device_name,
        )
        coreiot_client.on_rpc = coreiot_bridge.handle_rpc
    else:
        # The RPC mapping is still exposed for /api/coreiot/rpc/simulate, so
        # it can be tested and demonstrated without a platform connection.
        from .coreiot import CoreIotBridge

        coreiot_bridge = CoreIotBridge(commands=commands, registry=registry, automation=automation)
    app.state.coreiot = coreiot_client
    app.state.coreiot_bridge = coreiot_bridge

    telemetry = TelemetryService(
        registry=registry, db=db, bus=bus, mqtt=mqtt,
        automation=automation, detector=detector, coreiot=coreiot_client,
        publish_anomalies=settings.anomaly_publish_events,
    )
    app.state.telemetry = telemetry

    # --- optional: LLM agent ---
    from homepilot_ai.llm import DeepSeekAgent, ToolRegistry

    tool_registry = ToolRegistry(
        registry=registry, commands=commands, automation=automation, db=db
    )
    app.state.tool_registry = tool_registry
    app.state.agent = DeepSeekAgent(
        api_key=settings.deepseek_api_key,
        tools=tool_registry,
        base_url=settings.deepseek_base_url,
        model=settings.deepseek_model,
        timeout_s=settings.deepseek_timeout_s,
        max_tool_rounds=settings.deepseek_max_tool_rounds,
        temperature=settings.deepseek_temperature,
        mock_mode=settings.mock_mode,
    )

    # --- optional: speech-to-text ---
    if settings.stt_enabled:
        from homepilot_ai.stt import PhoWhisperService

        app.state.stt = PhoWhisperService(
            model_name=settings.stt_model,
            language=settings.stt_language,
            device=settings.stt_device,
        )
    else:
        app.state.stt = None

    # Attach MQTT handlers BEFORE connecting so the retained-message burst that
    # follows CONNACK is not dropped.
    mqtt.on_telemetry = telemetry.handle_telemetry
    mqtt.on_state = telemetry.handle_state
    mqtt.on_status = telemetry.handle_status
    mqtt.on_ack = commands.handle_ack

    async def _on_connection_change(connected: bool) -> None:
        bus.emit("mqtt_status", connected=connected)

    mqtt.on_connection_change = _on_connection_change


async def _background_sweep(app: FastAPI) -> None:
    """Mark silent devices offline; a dead node that never sent an LWT."""
    registry: DeviceRegistry = app.state.registry
    bus: EventBus = app.state.bus
    db: Database = app.state.db
    while True:
        try:
            await asyncio.sleep(SWEEP_INTERVAL_S)
            for rec in registry.sweep_offline():
                await db.add_event(
                    rec.last_seen_ts, "device_presence",
                    f"{rec.device_id} went silent (no message within the grace period)",
                    severity="warning", device_id=rec.device_id, data={"online": False},
                )
                bus.emit("device_status", device_id=rec.device_id, online=False, device=rec.to_dict())
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("offline sweep failed")


async def _background_prune(app: FastAPI, retention_hours: int) -> None:
    telemetry: TelemetryService = app.state.telemetry
    while True:
        try:
            await asyncio.sleep(PRUNE_INTERVAL_S)
            await telemetry.prune(retention_hours)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("telemetry prune failed")


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    log.info(
        "starting %s v%s (MOCK_MODE=%s, mqtt=%s:%s)",
        settings.app_name, VERSION, settings.mock_mode, settings.mqtt_host, settings.mqtt_port,
    )
    await _build_services(app, settings)

    connected = await app.state.mqtt.start(wait_s=5.0)
    if not connected:
        log.warning(
            "gateway is up but MQTT is not connected -- the API answers and "
            "/api/system/health reports 'degraded' until the broker is reachable"
        )

    if app.state.coreiot is not None:
        await app.state.coreiot.start(wait_s=5.0)

    tasks = [
        asyncio.create_task(_background_sweep(app), name="offline-sweep"),
        asyncio.create_task(
            _background_prune(app, settings.telemetry_retention_hours), name="telemetry-prune"
        ),
    ]
    app.state.background_tasks = tasks

    try:
        yield
    finally:
        log.info("shutting down")
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if app.state.coreiot is not None:
            await app.state.coreiot.stop()
        await app.state.mqtt.stop()
        if (agent := getattr(app.state, "agent", None)) is not None:
            await agent.aclose()
        await app.state.db.close()
        log.info("shutdown complete")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    app = FastAPI(
        title=settings.app_name,
        version=VERSION,
        description=(
            "LLM-powered voice-controlled smart home gateway. "
            "Bridges MQTT devices (real or virtual ESP32) to a dashboard, "
            "a DeepSeek assistant, Vietnamese speech recognition, "
            "on-device anomaly detection and CoreIOT."
        ),
        lifespan=lifespan,
        docs_url="/docs",
        openapi_url="/openapi.json",
    )
    app.state.settings = settings

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    for router in (
        routes_system.router,
        routes_devices.router,
        routes_telemetry.router,
        routes_automation.router,
        routes_ai.router,
        routes_stt.router,
        routes_coreiot.router,
    ):
        app.include_router(router)
    app.include_router(ws.router)

    @app.get("/", tags=["system"], summary="Service banner")
    async def root() -> dict[str, Any]:
        return {
            "service": settings.app_name,
            "version": VERSION,
            "mock_mode": settings.mock_mode,
            "docs": "/docs",
            "health": "/api/system/health",
            "websocket": "/ws",
        }

    @app.exception_handler(Exception)
    async def unhandled(request: Any, exc: Exception) -> JSONResponse:
        log.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content={"detail": "internal server error", "error": type(exc).__name__},
        )

    return app


app = create_app()
