"""Точка входа сборщика телеметрии и диагностики MeshCore."""

import asyncio
import sys
import time

from __init__ import __version__ as pkg_version
from collector import __version__ as collector_version
from collector import run_collector
from config import Settings
from config import __version__ as config_version
from logger import __version__ as logger_version
from logger import create_logger, log_op
from serial_diag import __version__ as diag_version
from serial_diag import check_runtime_paths, get_port_description, select_port_and_diagnose
from storage import TelemetryStorage
from storage import __version__ as storage_version

__version__ = "0.5.1"
__module_name__ = "main"


async def async_main() -> int:
    t_start = time.monotonic()
    settings = Settings()
    logger = create_logger(settings.debug_log_path, settings.log_level)

    versions_str = (
        f"main={__version__}, pkg={pkg_version}, config={config_version}, "
        f"logger={logger_version}, serial_diag={diag_version}, "
        f"storage={storage_version}, collector={collector_version}"
    )
    log_op(logger, "INIT", f"Старт | версий модулей: {versions_str}", "INFO")
    log_op(
        logger,
        "INIT",
        f"Параметры | port={settings.serial_port!r} | baud={settings.baudrate} | "
        f"fallback={settings.port_fallback} | extra={settings.include_extra_ports} | "
        f"ttys={settings.include_legacy_ttys} | db={settings.db_path!r} | "
        f"log={settings.debug_log_path!r} | cmds={settings.probe_commands}",
        "DEBUG",
    )

    if not check_runtime_paths(logger, settings.db_path, settings.debug_log_path):
        log_op(
            logger,
            "INIT",
            "Проверка путей/прав для БД или дебаг-лога не пройдена. Останавливаю работу.",
            "ERROR",
            (time.monotonic() - t_start) * 1000,
        )
        return 1

    selected_port = select_port_and_diagnose(
        logger=logger,
        configured_port=settings.serial_port,
        baudrate=settings.baudrate,
        commands=settings.probe_commands,
        allow_fallback=settings.port_fallback,
        include_extra=settings.include_extra_ports,
        include_legacy_ttys=settings.include_legacy_ttys,
    )
    if not selected_port:
        log_op(
            logger,
            "INIT",
            "Рабочий порт не найден/не выбран. Завершаю работу.",
            "ERROR",
            (time.monotonic() - t_start) * 1000,
        )
        return 1

    port_desc = get_port_description(selected_port)
    log_op(
        logger,
        "PORT_INFO",
        f"Выбран порт {selected_port} @ {settings.baudrate} | описание: {port_desc}",
        "INFO",
    )

    storage = TelemetryStorage(settings.db_path, logger)
    await storage.open()
    try:
        await storage.write_diag(
            "INFO",
            "INIT",
            f"Выбран порт {selected_port} @ {settings.baudrate} ({port_desc})",
        )
        await run_collector(
            port=selected_port,
            baudrate=settings.baudrate,
            storage=storage,
            logger=logger,
        )
    finally:
        await storage.close()

    log_op(logger, "EXIT", "Работа завершена", "INFO", (time.monotonic() - t_start) * 1000)
    return 0


def main() -> None:
    sys.exit(asyncio.run(async_main()))


if __name__ == "__main__":
    main()