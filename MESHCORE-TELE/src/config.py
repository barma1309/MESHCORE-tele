"""Configuration model and environment parsing for the MeshCore telemetry collector."""

from __future__ import annotations

import os
from dataclasses import dataclass

__version__ = "0.9.4"


def _parse_int_env(name: str, default: int, min_value: int | None = None) -> int:
    """Parse an integer environment variable with fallback and optional lower bound."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    if min_value is not None and value < min_value:
        return default
    return value


def _parse_float_env(name: str, default: float, min_value: float | None = None) -> float:
    """Parse a float environment variable (supporting comma or dot decimals) with fallback."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip().replace(",", "."))
    except ValueError:
        return default
    if min_value is not None and value < min_value:
        return default
    return value


def _parse_bool_env(name: str, default: bool) -> bool:
    """Parse a boolean environment variable using common falsy string representations."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


@dataclass(slots=True)
class Settings:
    """Runtime settings for serial connection, polling, storage, and startup prompt."""

    port: str = "COM11"
    baudrate: int = 115200
    db_path: str = "meshcore_telemetry.db"
    metrics_interval_sec: float = 60.0
    reconnect_delay_sec: float = 3.0
    config_window_enabled: bool = True
    config_window_timeout_sec: int = 30

    @classmethod
    def from_env(cls) -> "Settings":
        """Build a Settings instance from MESHCORE_* environment variables."""
        port = (os.getenv("MESHCORE_PORT") or "COM11").strip() or "COM11"
        db_path = (
            (os.getenv("MESHCORE_DB_PATH") or "meshcore_telemetry.db").strip()
            or "meshcore_telemetry.db"
        )
        return cls(
            port=port,
            baudrate=_parse_int_env("MESHCORE_BAUDRATE", default=115200, min_value=1200),
            db_path=db_path,
            metrics_interval_sec=_parse_float_env(
                "MESHCORE_METRICS_INTERVAL", default=60.0, min_value=1.0
            ),
            reconnect_delay_sec=_parse_float_env(
                "MESHCORE_RECONNECT_DELAY", default=3.0, min_value=0.5
            ),
            config_window_enabled=_parse_bool_env("MESHCORE_CONFIG_WINDOW", default=True),
            config_window_timeout_sec=_parse_int_env(
                "MESHCORE_CONFIG_WINDOW_TIMEOUT", default=30, min_value=1
            ),
        )