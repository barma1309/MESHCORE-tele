"""Конфигурация путей, скоростей, команд диагностики и списков портов."""

import os

__version__ = "0.4.0"
__module_name__ = "config"

COMMON_ACM_PORTS: list[str] = [
    "/dev/ttyACM0",
    "/dev/ttyACM1",
]

EXTRA_CANDIDATE_PATTERNS: list[str] = [
    "/dev/serial/by-id/*",
    "/dev/ttyUSB*",
]

LEGACY_TTYS_PATTERNS: list[str] = [
    "/dev/ttyS*",
]


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


class Settings:
    """Настройки приложения, загружаемые из переменных окружения."""

    __version__ = __version__

    def __init__(self) -> None:
        self.serial_port: str = os.getenv("MESHCORE_PORT", "auto").strip()
        self.baudrate: int = int(os.getenv("MESHCORE_BAUDRATE", "115200"))
        self.db_path: str = os.getenv("MESHCORE_DB", "meshcore_telemetry.db")
        self.debug_log_path: str = os.getenv("MESHCORE_DEBUG_LOG", "meshcore_debug.log")
        self.log_level: str = os.getenv("MESHCORE_LOG_LEVEL", "DEBUG").strip().upper()
        self.port_fallback: bool = _env_bool("MESHCORE_PORT_FALLBACK", True)
        self.include_extra_ports: bool = _env_bool("MESHCORE_INCLUDE_EXTRA", True)
        self.include_legacy_ttys: bool = _env_bool("MESHCORE_INCLUDE_TTYS", False)
        self.probe_commands: list[str] = [
            cmd.strip()
            for cmd in os.getenv("MESHCORE_PROBE_CMDS", "ver,help,?").split(",")
            if cmd.strip()
        ]
        