"""SQLite storage backend for MeshCore events and telemetry snapshots."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__version__ = "0.9.4"


def _serialize_event(event: Any) -> str:
    """Serialize an event or its payload into a JSON string for SQLite storage."""
    if event is None:
        return "{}"
    if isinstance(event, str):
        return json.dumps({"raw": event}, ensure_ascii=False)
    if isinstance(event, dict):
        return json.dumps(event, ensure_ascii=False, default=str)
    payload = getattr(event, "payload", None)
    if payload is not None:
        try:
            return json.dumps(payload, ensure_ascii=False, default=str)
        except TypeError:
            return json.dumps({"payload": str(payload)}, ensure_ascii=False)
    return json.dumps({"repr": repr(event)}, ensure_ascii=False)


class TelemetryStorage:
    """Manages the SQLite database in WAL mode with indexes for event and time queries."""

    def __init__(self, db_path: str | Path = "meshcore_telemetry.db") -> None:
        self.db_path = Path(db_path)
        self._conn: sqlite3.Connection | None = None

    async def initialize(self) -> None:
        """Create parent directories, open SQLite connection, and ensure schema/indexes exist."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meshcore_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_utc TEXT NOT NULL,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_meshcore_events_type
            ON meshcore_events (event_type);
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_meshcore_events_ts_utc
            ON meshcore_events (ts_utc);
            """
        )
        conn.commit()
        self._conn = conn

    async def record_event(self, event_name: str, event: Any) -> None:
        """Insert a single timestamped MeshCore event into `meshcore_events`."""
        if self._conn is None:
            await self.initialize()
        assert self._conn is not None
        ts_utc = datetime.now(timezone.utc).isoformat()
        payload_json = _serialize_event(event)
        self._conn.execute(
            """
            INSERT INTO meshcore_events (ts_utc, event_type, payload_json)
            VALUES (?, ?, ?)
            """,
            (ts_utc, event_name, payload_json),
        )
        self._conn.commit()

    async def close(self) -> None:
        """Flush pending changes and close the SQLite connection."""
        if self._conn is not None:
            try:
                self._conn.commit()
            finally:
                self._conn.close()
                self._conn = None