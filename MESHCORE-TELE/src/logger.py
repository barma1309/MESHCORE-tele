"""Дебаг-журнал и трассировка операций с таймингами."""

import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler

__version__ = "0.4.0"
__module_name__ = "logger"

TRACE_LEVEL = 5
logging.addLevelName(TRACE_LEVEL, "TRACE")


def _trace(self: logging.Logger, message: str, *args, **kwargs) -> None:
    if self.isEnabledFor(TRACE_LEVEL):
        self._log(TRACE_LEVEL, message, args, **kwargs)


logging.Logger.trace = _trace  # type: ignore[attr-defined]


def create_logger(log_path: str, level_name: str, name: str = "meshcore_diag") -> logging.Logger:
    """Создаёт логгер с выводом в stdout и ротацией в файл журнала."""
    logger = logging.getLogger(name)
    logger.setLevel(TRACE_LEVEL)
    logger.handlers.clear()
    logger.propagate = False

    level_map = {
        "TRACE": TRACE_LEVEL,
        "DEBUG": logging.DEBUG,
        "INFO": logging.INFO,
        "WARN": logging.WARNING,
        "WARNING": logging.WARNING,
        "ERROR": logging.ERROR,
    }
    console_level = level_map.get(level_name.upper(), logging.DEBUG)

    formatter = logging.Formatter(
        fmt="%(asctime)s.%(msecs)03dZ | %(levelname)-5s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    formatter.converter = time.gmtime

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(console_level)
    console_handler.setFormatter(formatter)

    log_dir = os.path.dirname(os.path.abspath(log_path))
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)

    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setLevel(TRACE_LEVEL)
    file_handler.setFormatter(formatter)

    logger.addHandler(console_handler)
    logger.addHandler(file_handler)
    return logger


def log_op(
    logger: logging.Logger,
    stage: str,
    msg: str,
    level: str = "DEBUG",
    elapsed_ms: float | None = None,
) -> None:
    """Записывает структурированное сообщение об операции и её длительности."""
    timing = f" ({elapsed_ms:.1f} ms)" if elapsed_ms is not None else ""
    line = f"[{stage}]{timing} {msg}"
    lvl = level.upper()
    if lvl == "TRACE":
        logger.trace(line)
    elif lvl == "INFO":
        logger.info(line)
    elif lvl in ("WARN", "WARNING"):
        logger.warning(line)
    elif lvl == "ERROR":
        logger.error(line)
    else:
        logger.debug(line)

        