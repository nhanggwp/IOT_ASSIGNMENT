"""Environment-driven configuration for the HomePilot gateway.

Everything that differs between a laptop, a lab bench and CI lives here, so no
module reads ``os.environ`` directly. Secrets (DeepSeek key, CoreIOT token)
have empty defaults: the matching feature degrades to a clearly-reported
"not configured" state rather than crashing or pretending to work.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ----------------------------------------------------------------- core --
    mock_mode: bool = Field(
        default=True,
        description=(
            "True: the virtual ESP32 supplies telemetry and executes commands. "
            "False: only real hardware does. The MQTT contract is identical in "
            "both modes -- this flag only changes who is on the other end."
        ),
    )
    app_name: str = "HomePilot AI Gateway"
    log_level: str = "INFO"
    environment: Literal["dev", "test", "prod"] = "dev"

    # ----------------------------------------------------------------- http --
    host: str = "0.0.0.0"
    port: int = 8000
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"

    # ----------------------------------------------------------------- mqtt --
    mqtt_host: str = "localhost"
    mqtt_port: int = 1883
    mqtt_username: str = ""
    mqtt_password: str = ""
    mqtt_client_id: str = "homepilot-gateway"
    mqtt_keepalive: int = 30
    mqtt_tls: bool = False

    # ------------------------------------------------------------- database --
    database_path: Path = REPO_ROOT / "data" / "homepilot.db"
    telemetry_retention_hours: int = 72

    # ------------------------------------------------------------- devices --
    controller_device_id: str = "esp32-controller-01"
    sensor_device_id: str = "esp32-sensor-01"
    command_timeout_s: float = 6.0
    device_offline_after_s: int = 90

    # ------------------------------------------------------------- deepseek --
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"
    deepseek_timeout_s: float = 60.0
    deepseek_max_tool_rounds: int = 6
    deepseek_temperature: float = 0.3

    # ------------------------------------------------------------------ stt --
    stt_enabled: bool = True
    #: "deepseek": DeepSeek's hosted ASR (sends audio to api.deepseek.com, uses
    #: DEEPSEEK_API_KEY), with PhoWhisper as the fallback when it is unreachable.
    #: "phowhisper": local PhoWhisper only; audio never leaves the machine.
    stt_engine: Literal["deepseek", "phowhisper"] = "phowhisper"
    stt_model: str = "vinai/PhoWhisper-small"
    stt_language: str = "vi"
    stt_device: str = "cpu"
    stt_max_upload_mb: int = 25
    stt_upload_dir: Path = REPO_ROOT / "data" / "uploads"

    # -------------------------------------------------------------- anomaly --
    anomaly_enabled: bool = True
    anomaly_model_path: Path = REPO_ROOT / "ai" / "models" / "anomaly_iforest.joblib"
    anomaly_min_samples: int = 20
    anomaly_publish_events: bool = True

    # --------------------------------------------------------------- coreiot --
    coreiot_enabled: bool = False
    coreiot_host: str = "app.coreiot.io"
    coreiot_mqtt_port: int = 1883
    coreiot_http_url: str = "https://app.coreiot.io"
    coreiot_access_token: str = ""
    coreiot_device_name: str = "HomePilot-Gateway"
    #: T15: also publish each node as its own CoreIOT device via the Gateway
    #: MQTT API. Needs "Is gateway" enabled on the token's device in CoreIOT.
    coreiot_gateway_mode: bool = False
    coreiot_username: str = ""
    coreiot_password: str = ""

    # ----------------------------------------------------------- automation --
    automation_enabled: bool = True
    automation_eval_interval_s: float = 5.0
    automation_min_retrigger_s: int = 60

    @field_validator("log_level")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.upper()

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def deepseek_configured(self) -> bool:
        return bool(self.deepseek_api_key.strip())

    @property
    def coreiot_configured(self) -> bool:
        return bool(self.coreiot_access_token.strip())

    def ensure_dirs(self) -> None:
        """Create the directories the gateway writes into."""
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.stt_upload_dir.mkdir(parents=True, exist_ok=True)
        self.anomaly_model_path.parent.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    """Process-wide settings singleton (cached so .env is read once)."""
    return Settings()


def reset_settings_cache() -> None:
    """Drop the cache -- used by tests that patch environment variables."""
    get_settings.cache_clear()


def settings_from_env(**overrides: object) -> Settings:
    """Build a fresh Settings, ignoring the cache. Handy in tests."""
    merged = {k: v for k, v in overrides.items() if v is not None}
    return Settings(**merged)  # type: ignore[arg-type]


IS_PYTEST = "PYTEST_CURRENT_TEST" in os.environ
