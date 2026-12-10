"""Хранение событий MeshCore и дебаг-записей в SQLite."""

import json
import logging
import time
from datetime import datetime, timezone
import aiosqlite

from logger import log_op

__version__ = "0.4.0"
__module_name__ = "storage"

CREATE_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS meshcore_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meshcore_debug_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    level TEXT NOT NULL,
    stage TEXT NOT NULL,
    message TEXT NOT NULL
);
"""


def serialize_payload(event) -> str:
    payload = getattr(event, "payload", event)
    try:
        return json.dumps(payload, default=str, ensure_ascii=False)
    except TypeError:
        return json.dumps({"raw": str(payload)}, ensure_ascii=False)


class TelemetryStorage:
    """Асинхронная обёртка над SQLite для записи событий и диагностики."""

    __version__ = __version__

    def __init__(self, db_path: str, logger: logging.Logger) -> None:
        self.db_path = db_path
        self.logger = logger
        self._conn: aiosqlite.Connection | None = None

    async def open(self) -> None:
        t0 = time.monotonic()
        log_op(self.logger, "DB:OPEN", f"Открываю SQLite базу {self.db_path}", "DEBUG")
        self._conn = await aiosqlite.connect(self.db_path)
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.executescript(CREATE_TABLES_SQL)
        await self._conn.commit()
        log_op(
            self.logger,
            "DB:OPEN",
            "База SQLite инициализирована (WAL, таблицы готовы)",
            "INFO",
            (time.monotonic() - t0) * 1000,
        )

    async def write_event(self, event_name: str, event) -> None:
        if self._conn is None:
            return
        t0 = time.monotonic()
        ts_utc = datetime.now(timezone.utc).isoformat()
        payload_json = serialize_payload(event)
        log_op(
            self.logger,
            "DB:EVENT",
            f"Записываю событие {event_name} ({len(payload_json)} симв.)",
            "TRACE",
        )
        await self._conn.execute(
            "INSERT INTO meshcore_events (ts_utc, event_type, payload_json) VALUES (?, ?, ?)",
            (ts_utc, event_name, payload_json),
        )
        await self._conn.commit()
        log_op(
            self.logger,
            "DB:EVENT",
            f"Событие {event_name} записано",
            "DEBUG",
            (time.monotonic() - t0) * 1000,
        )

    async def write_diag(self, level: str, stage: str, message: str) -> None:
        if self._conn is None:
            return
        ts_utc = datetime.now(timezone.utc).isoformat()
        await self._conn.execute(
            "INSERT INTO meshcore_debug_log (ts_utc, level, stage, message) VALUES (?, ?, ?, ?)",
            (ts_utc, level, stage, message),
        )
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
            log_op(self.logger, "DB:CLOSE", "Соединение с SQLite закрыто", "DEBUG")