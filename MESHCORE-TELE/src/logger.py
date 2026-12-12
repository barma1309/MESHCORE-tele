"""Structured console and file logger with stage tags and elapsed timing helpers."""

from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

__version__ = "0.9.4"

# Standard LogRecord attributes excluded when formatting custom `extra` fields
_RESERVED_RECORD_ATTRS = frozenset({
    "name",
    "msg",
    "args",
    "levelname",
    "levelno",
    "pathname",
    "filename",
    "module",
    "exc_info",
    "exc_text",
    "stack_info",
    "lineno",
    "funcName",
    "created",
    "msecs",
    "relativeCreated",
    "thread",
    "threadName",
    "processName",
    "process",
    "message",
    "asctime",
    "taskName",
})


class _DetailedFormatter(logging.Formatter):
    """Formatter that appends custom `extra` key-value pairs and exception tracebacks."""

    def __init__(self, json_extra: bool = False) -> None:
        super().__init__(
            fmt=(
                "%(asctime)s.%(msecs)03d [%(levelname)s] "
                "[%(name)s:%(funcName)s:%(lineno)d] %(message)s"
            ),
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        self.json_extra = json_extra

    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        extras = {
            k: v
            for k, v in record.__dict__.items()
            if k not in _RESERVED_RECORD_ATTRS and not k.startswith("_")
        }
        if extras:
            if self.json_extra:
                extra_str = json.dumps(extras, ensure_ascii=False, default=str)
            else:
                extra_str = " ".join(f"{k}={v!r}" for k, v in extras.items())
            base = f"{base} | {extra_str}"
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            base = f"{base}\n{record.exc_text}"
        return base


def create_logger(
    name: str = "meshcore_tele",
    log_file: str | Path | None = "meshcore_debug.log",
    level: int | str = logging.DEBUG,
    console_level: int | str = logging.DEBUG,
    json_extra: bool = False,
) -> logging.Logger:
    """Configure and return a logger writing to stdout and an optional UTF-8 log file."""
    logger = logging.getLogger(name)
    logger.setLevel(level)
    logger.propagate = False

    if logger.handlers:
        logger.handlers.clear()

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(console_level)
    console_handler.setFormatter(_DetailedFormatter(json_extra=json_extra))
    logger.addHandler(console_handler)

    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(path, mode="a", encoding="utf-8")
        file_handler.setLevel(level)
        file_handler.setFormatter(_DetailedFormatter(json_extra=json_extra))
        logger.addHandler(file_handler)

    return logger


def log_op(
    logger: logging.Logger | None,
    stage: str,
    message: str,
    level: str = "INFO",
    started_at: float | None = None,
    **extra: Any,
) -> None:
    """Emit a structured log record with a pipeline stage and optional elapsed duration."""
    if logger is None:
        return
    payload: dict[str, Any] = {"stage": stage, **extra}
    if started_at is not None:
        payload["elapsed_ms"] = round((time.perf_counter() - started_at) * 1000.0, 2)

    lvl_name = level.upper()
    if lvl_name == "WARN":
        lvl_name = "WARNING"
    lvl = getattr(logging, lvl_name, logging.INFO)
    logger.log(lvl, message, extra=payload)