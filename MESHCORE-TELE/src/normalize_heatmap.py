"""Нормализация событий MeshCore из SQLite в таблицу для тепловой карты."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__version__ = "0.8.0"
__module_name__ = "normalize_heatmap"

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "meshcore_telemetry.db"
DEFAULT_BUCKET_SEC = 300  # 5 минут

EVENT_COL_CANDIDATES = ("event_type", "event", "ev_type", "type")
PAYLOAD_COL_CANDIDATES = ("payload_json", "payload", "data", "raw_json", "json_payload", "body")
TS_COL_CANDIDATES = ("ts_utc", "ts", "ts_iso", "timestamp", "created_at", "time", "recorded_at")


def _list_tables_and_cols(conn: sqlite3.Connection) -> dict[str, list[str]]:
    tables = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    result: dict[str, list[str]] = {}
    for tbl in tables:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()]
        result[tbl] = cols
    return result


def _pick_col(cols: list[str], candidates: tuple[str, ...]) -> str | None:
    cols_lower = {c.lower(): c for c in cols}
    for cand in candidates:
        if cand.lower() in cols_lower:
            return cols_lower[cand.lower()]
    return None


def _detect_events_source(conn: sqlite3.Connection) -> tuple[str, str, str, str, str]:
    """Возвращает (table_name, pk_expr, ts_col, ev_col, payload_col)."""
    schema = _list_tables_and_cols(conn)
    for tbl, cols in schema.items():
        if tbl in ("heatmap_links", "meshcore_debug_log", "diag_logs", "diagnostics"):
            continue
        ev_col = _pick_col(cols, EVENT_COL_CANDIDATES)
        payload_col = _pick_col(cols, PAYLOAD_COL_CANDIDATES)
        ts_col = _pick_col(cols, TS_COL_CANDIDATES)
        if ev_col and payload_col and ts_col:
            pk_expr = "id" if any(c.lower() == "id" for c in cols) else "rowid"
            return tbl, pk_expr, ts_col, ev_col, payload_col

    details = "\n".join(f"  - {t}: {c}" for t, c in schema.items()) or "  (таблиц нет)"
    raise RuntimeError(
        "Не найдена таблица сырых событий с колонками события, payload и времени.\n"
        f"Таблицы в БД:\n{details}"
    )


def _detect_observer_from_db(conn: sqlite3.Connection) -> tuple[str | None, str | None]:
    """Пытается извлечь имя узла и префикс ключа наблюдателя из записей DEVICE_INFO / логов."""
    obs_node: str | None = None
    obs_key_prefix: str | None = None

    schema = _list_tables_and_cols(conn)
    for tbl, cols in schema.items():
        if tbl == "heatmap_links":
            continue
        msg_col = _pick_col(cols, ("message", "msg", "payload_json", "payload"))
        if not msg_col:
            continue
        try:
            rows = conn.execute(
                f"SELECT {msg_col} FROM {tbl} WHERE {msg_col} LIKE '%DEVICE_INFO%' OR {msg_col} LIKE '%Katrina_comp%' ORDER BY rowid DESC LIMIT 50"
            ).fetchall()
        except sqlite3.OperationalError:
            continue

        for (raw,) in rows:
            text = str(raw or "")
            if not obs_node:
                m_name = re.search(r"\bname=([^\s\"',}]+)", text)
                if m_name:
                    obs_node = m_name.group(1)
                elif "Katrina_comp" in text:
                    obs_node = "Katrina_comp"
            if not obs_key_prefix:
                m_key = re.search(r"\b([0-9a-fA-F]{12,64})\b", text)
                if m_key and "adv_key" not in text and "raw_hex" not in text and "payload" not in text:
                    obs_key_prefix = m_key.group(1).lower()[:12]
            if obs_node and obs_key_prefix:
                break
        if obs_node:
            break

    return obs_node, obs_key_prefix


def _parse_iso_to_epoch(ts_val: Any) -> float:
    if isinstance(ts_val, (int, float)):
        return float(ts_val)
    if not ts_val:
        return datetime.now(timezone.utc).timestamp()
    s = str(ts_val).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return datetime.now(timezone.utc).timestamp()


def _bucket_iso(epoch_sec: float, bucket_sec: int) -> str:
    floored = int(epoch_sec // bucket_sec) * bucket_sec
    return datetime.fromtimestamp(floored, tz=timezone.utc).isoformat()


def _split_path_hops(path_hex: str, path_hash_size: int) -> list[str]:
    """Разбивает hex-строку пути на отдельные идентификаторы ретрансляторов."""
    clean = (path_hex or "").strip().lower()
    if not clean:
        return []
    step = max(1, int(path_hash_size or 1)) * 2
    return [clean[i : i + step] for i in range(0, len(clean), step) if clean[i : i + step]]


def _is_hex_id(value: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{2,64}", value))


def _build_repeater_alias_map(
    conn: sqlite3.Connection,
    rows: list[tuple[Any, ...]],
) -> dict[str, str]:
    """
    Строит карту склейки коротких hex-префиксов ретрансляторов в более длинные идентификаторы
    (например, 'c4' -> 'c46295' или 'c46295ee...'), если нет неоднозначного совпадения.
    """
    candidates: set[str] = set()

    try:
        existing_repeaters = conn.execute(
            "SELECT DISTINCT repeater_id FROM heatmap_links WHERE repeater_id IS NOT NULL"
        ).fetchall()
        for (rep_id,) in existing_repeaters:
            val = str(rep_id).strip().lower()
            if _is_hex_id(val):
                candidates.add(val)
    except sqlite3.OperationalError:
        pass

    for _, _, _, payload_raw in rows:
        data = _parse_payload_dict(payload_raw)
        if not data:
            continue
        path_hex = str(data.get("path") or "").strip().lower()
        path_hash_size = int(data.get("path_hash_size") or 1)
        for hop in _split_path_hops(path_hex, path_hash_size):
            if _is_hex_id(hop):
                candidates.add(hop)

        adv_key = str(data.get("adv_key") or "").strip().lower()
        if _is_hex_id(adv_key) and int(data.get("adv_type") or 0) == 2:
            candidates.add(adv_key[:12])

    sorted_cands = sorted(candidates, key=lambda s: (len(s), s))
    matches_by_short: dict[str, set[str]] = defaultdict(set)

    for i, short_id in enumerate(sorted_cands):
        for longer_id in sorted_cands[i + 1 :]:
            if len(longer_id) > len(short_id) and longer_id.startswith(short_id):
                matches_by_short[short_id].add(longer_id)

    alias_map: dict[str, str] = {}
    for short_id, longer_set in matches_by_short.items():
        if not longer_set:
            continue
        # Предпочитаем самый длинный/частый канонический префикс (например, c46295 или c46295ee...)
        canonical = max(longer_set, key=lambda s: (len(s), s))
        alias_map[short_id] = canonical

    return alias_map


def _canonicalize_repeater_id(repeater_id: str, alias_map: dict[str, str]) -> str:
    clean = (repeater_id or "").strip()
    if not clean or clean == "DIRECT":
        return "DIRECT"
    lower = clean.lower()
    seen: set[str] = set()
    cur = lower
    while cur in alias_map and cur not in seen:
        seen.add(cur)
        cur = alias_map[cur]
    return cur


def _extract_sender_from_chan_text(text_val: Any) -> str | None:
    """Достаёт имя отправителя из строк вида 'Adventurer69: Alo bratwa'."""
    if not isinstance(text_val, str) or not text_val.strip():
        return None
    m = re.match(r"^\s*([^:]{1,40}):\s+", text_val)
    if m:
        sender = m.group(1).strip()
        if sender:
            return sender
    return None


def _parse_payload_dict(payload_raw: Any) -> dict[str, Any] | None:
    if not payload_raw:
        return None
    try:
        data = json.loads(payload_raw) if isinstance(payload_raw, str) else dict(payload_raw)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _build_pkt_hash_name_map(
    rows: list[tuple[Any, ...]],
    conn: sqlite3.Connection,
    events_table: str,
    pk_expr: str,
    ev_col: str,
    payload_col: str,
) -> dict[str, str]:
    """Собирает соответствие pkt_hash -> имя отправителя из CHANNEL_MSG_RECV и RX_LOG_DATA (ADVERT)."""
    name_by_hash: dict[str, str] = {}

    try:
        existing = conn.execute(
            """
            SELECT pkt_hash, companion_id
            FROM heatmap_links
            WHERE pkt_hash IS NOT NULL
              AND companion_id IS NOT NULL
              AND companion_id NOT LIKE 'pkt_%'
              AND companion_id != 'unknown_companion'
            """
        ).fetchall()
        for p_hash, comp_id in existing:
            if p_hash and comp_id and str(p_hash) not in name_by_hash:
                name_by_hash[str(p_hash)] = str(comp_id)
    except sqlite3.OperationalError:
        pass

    try:
        recent_chan_rows = conn.execute(
            f"""
            SELECT {pk_expr}, {payload_col}
            FROM {events_table}
            WHERE {ev_col} = 'CHANNEL_MSG_RECV'
            ORDER BY {pk_expr} DESC
            LIMIT 200
            """
        ).fetchall()
        chan_senders_by_pk: list[tuple[int, str]] = []
        for c_pk, c_payload_raw in recent_chan_rows:
            c_data = _parse_payload_dict(c_payload_raw)
            if not c_data:
                continue
            sender = _extract_sender_from_chan_text(c_data.get("text"))
            if sender:
                chan_senders_by_pk.append((int(c_pk), sender))

        if chan_senders_by_pk:
            for r_pk, _, r_ev, r_payload_raw in rows:
                if str(r_ev) != "RX_LOG_DATA":
                    continue
                r_data = _parse_payload_dict(r_payload_raw)
                if not r_data or r_data.get("pkt_hash") is None:
                    continue
                p_hash = str(r_data["pkt_hash"])
                if p_hash in name_by_hash:
                    continue
                candidates = [s for c_id, s in chan_senders_by_pk if 0 < (c_id - int(r_pk)) <= 5]
                if candidates:
                    name_by_hash[p_hash] = candidates[0]
    except sqlite3.OperationalError:
        pass

    for _, _, ev_type, payload_raw in rows:
        data = _parse_payload_dict(payload_raw)
        if not data:
            continue
        p_hash = data.get("pkt_hash")
        if p_hash is None:
            continue
        p_hash_str = str(p_hash)
        if str(ev_type) == "CHANNEL_MSG_RECV":
            sender = _extract_sender_from_chan_text(data.get("text"))
            if sender:
                name_by_hash[p_hash_str] = sender
        elif data.get("adv_name"):
            name_by_hash.setdefault(p_hash_str, str(data["adv_name"]))

    return name_by_hash


def _extract_link_row(
    event_id: int,
    ts_raw: Any,
    event_type: str,
    payload_raw: Any,
    bucket_sec: int,
    pkt_name_map: dict[str, str],
    repeater_alias_map: dict[str, str],
    observer_node: str | None,
    observer_pubkey_prefix: str | None,
) -> dict[str, Any] | None:
    """Извлекает нормализованную запись качества линка из события."""
    data = _parse_payload_dict(payload_raw)
    if not data:
        return None

    snr = data.get("snr", data.get("SNR"))
    rssi = data.get("rssi", data.get("RSSI"))
    if snr is None and rssi is None:
        return None

    path_hex = str(data.get("path") or "").strip().lower()
    path_hash_size = int(data.get("path_hash_size") or 1)
    hops = _split_path_hops(path_hex, path_hash_size)

    raw_path_len = data.get("path_len")
    try:
        parsed_path_len = int(raw_path_len) if raw_path_len is not None else len(hops)
    except (ValueError, TypeError):
        parsed_path_len = len(hops)

    if parsed_path_len == 255:
        path_len = 0
    else:
        path_len = max(0, parsed_path_len)

    if path_len == 0 or not hops:
        repeater_id = "DIRECT"
    else:
        repeater_id = _canonicalize_repeater_id(hops[0], repeater_alias_map)

    pkt_hash = data.get("pkt_hash")
    pkt_hash_str = str(pkt_hash) if pkt_hash is not None else None

    sender_name = _extract_sender_from_chan_text(data.get("text"))
    mapped_name = pkt_name_map.get(pkt_hash_str) if pkt_hash_str else None

    companion_id = (
        data.get("adv_name")
        or sender_name
        or mapped_name
        or data.get("pubkey_prefix")
        or (str(data.get("adv_key"))[:12] if data.get("adv_key") else None)
        or (f"chan_{data['channel_idx']}" if data.get("channel_idx") is not None else None)
        or (f"pkt_{pkt_hash_str}" if pkt_hash_str else None)
        or "unknown_companion"
    )

    epoch_sec = _parse_iso_to_epoch(ts_raw)

    return {
        "source_event_id": int(event_id),
        "ts_iso": str(ts_raw),
        "bucket_iso": _bucket_iso(epoch_sec, bucket_sec),
        "observer_node": observer_node,
        "observer_pubkey_prefix": observer_pubkey_prefix,
        "event_type": str(event_type),
        "route_typename": data.get("route_typename"),
        "payload_typename": data.get("payload_typename") or data.get("type"),
        "pkt_hash": pkt_hash_str,
        "companion_id": str(companion_id),
        "repeater_id": str(repeater_id),
        "path_len": int(path_len),
        "path_hex": path_hex,
        "snr": float(snr) if snr is not None else None,
        "rssi": float(rssi) if rssi is not None else None,
    }


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS heatmap_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_event_id INTEGER NOT NULL UNIQUE,
            ts_iso TEXT NOT NULL,
            bucket_iso TEXT NOT NULL,
            observer_node TEXT,
            observer_pubkey_prefix TEXT,
            event_type TEXT NOT NULL,
            route_typename TEXT,
            payload_typename TEXT,
            pkt_hash TEXT,
            companion_id TEXT NOT NULL,
            repeater_id TEXT NOT NULL,
            path_len INTEGER NOT NULL,
            path_hex TEXT NOT NULL,
            snr REAL,
            rssi REAL
        )
        """
    )

    existing_cols = {
        r[1] for r in conn.execute("PRAGMA table_info(heatmap_links)").fetchall()
    }
    for col_name, col_type in (
        ("observer_node", "TEXT"),
        ("observer_pubkey_prefix", "TEXT"),
    ):
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE heatmap_links ADD COLUMN {col_name} {col_type}")

    conn.execute("DROP VIEW IF EXISTS v_heatmap_matrix")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_heatmap_bucket_pair
        ON heatmap_links (bucket_iso, companion_id, repeater_id)
        """
    )
    conn.execute(
        """
        CREATE VIEW v_heatmap_matrix AS
        SELECT
            bucket_iso,
            observer_node,
            observer_pubkey_prefix,
            companion_id,
            repeater_id,
            COUNT(*) AS sample_count,
            ROUND(AVG(snr), 2) AS avg_snr,
            MIN(snr) AS min_snr,
            MAX(snr) AS max_snr,
            ROUND(AVG(rssi), 1) AS avg_rssi
        FROM heatmap_links
        GROUP BY bucket_iso, observer_node, observer_pubkey_prefix, companion_id, repeater_id
        """
    )
    conn.commit()


def _backfill_existing_rows(conn: sqlite3.Connection, repeater_alias_map: dict[str, str]) -> None:
    """Обновляет companion_id и склеивает repeater_id в уже существующих строках heatmap_links."""
    rows = conn.execute(
        """
        SELECT pkt_hash, companion_id
        FROM heatmap_links
        WHERE pkt_hash IS NOT NULL
          AND companion_id IS NOT NULL
          AND companion_id NOT LIKE 'pkt_%'
          AND companion_id != 'unknown_companion'
        """
    ).fetchall()
    name_map: dict[str, str] = {}
    for p_hash, comp_id in rows:
        if p_hash and comp_id:
            name_map.setdefault(str(p_hash), str(comp_id))

    for p_hash, comp_name in name_map.items():
        conn.execute(
            """
            UPDATE heatmap_links
            SET companion_id = ?
            WHERE pkt_hash = ?
              AND (companion_id LIKE 'pkt_%' OR companion_id = 'unknown_companion')
            """,
            (comp_name, p_hash),
        )

    for short_id, canonical_id in repeater_alias_map.items():
        if short_id != canonical_id:
            conn.execute(
                """
                UPDATE heatmap_links
                SET repeater_id = ?
                WHERE lower(repeater_id) = ?
                """,
                (canonical_id, short_id),
            )


def run_normalization(
    db_path: Path,
    bucket_sec: int,
    rebuild: bool,
    observer_node: str | None = None,
    observer_pubkey_prefix: str | None = None,
) -> tuple[int, int]:
    """Обрабатывает события в SQLite и возвращает (прочитано_строк, добавлено_замеров)."""
    conn = sqlite3.connect(str(db_path))
    try:
        _init_schema(conn)
        if rebuild:
            conn.execute("DELETE FROM heatmap_links")
            conn.commit()

        auto_node, auto_key = _detect_observer_from_db(conn)
        final_node = observer_node or auto_node
        final_key = observer_pubkey_prefix.lower()[:12] if observer_pubkey_prefix else auto_key

        events_table, pk_expr, ts_col, ev_col, payload_col = _detect_events_source(conn)

        last_id_row = conn.execute(
            "SELECT COALESCE(MAX(source_event_id), 0) FROM heatmap_links"
        ).fetchone()
        last_source_id = int(last_id_row[0] if last_id_row else 0)

        rows = conn.execute(
            f"SELECT {pk_expr}, {ts_col}, {ev_col}, {payload_col} FROM {events_table} WHERE {pk_expr} > ? ORDER BY {pk_expr} ASC",
            (last_source_id,),
        ).fetchall()

        all_rows_for_aliases = conn.execute(
            f"SELECT {pk_expr}, {ts_col}, {ev_col}, {payload_col} FROM {events_table} ORDER BY {pk_expr} ASC"
        ).fetchall()
        repeater_alias_map = _build_repeater_alias_map(conn, all_rows_for_aliases)

        pkt_name_map = _build_pkt_hash_name_map(
            rows=rows,
            conn=conn,
            events_table=events_table,
            pk_expr=pk_expr,
            ev_col=ev_col,
            payload_col=payload_col,
        )

        to_insert: list[tuple[Any, ...]] = []
        for event_id, ts_raw, ev_type, payload_raw in rows:
            item = _extract_link_row(
                event_id=event_id,
                ts_raw=ts_raw,
                event_type=ev_type,
                payload_raw=payload_raw,
                bucket_sec=bucket_sec,
                pkt_name_map=pkt_name_map,
                repeater_alias_map=repeater_alias_map,
                observer_node=final_node,
                observer_pubkey_prefix=final_key,
            )
            if item is None:
                continue
            to_insert.append(
                (
                    item["source_event_id"],
                    item["ts_iso"],
                    item["bucket_iso"],
                    item["observer_node"],
                    item["observer_pubkey_prefix"],
                    item["event_type"],
                    item["route_typename"],
                    item["payload_typename"],
                    item["pkt_hash"],
                    item["companion_id"],
                    item["repeater_id"],
                    item["path_len"],
                    item["path_hex"],
                    item["snr"],
                    item["rssi"],
                )
            )

        before_changes = conn.total_changes
        if to_insert:
            conn.executemany(
                """
                INSERT OR IGNORE INTO heatmap_links (
                    source_event_id, ts_iso, bucket_iso,
                    observer_node, observer_pubkey_prefix,
                    event_type, route_typename, payload_typename, pkt_hash,
                    companion_id, repeater_id, path_len, path_hex, snr, rssi
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                to_insert,
            )

        _backfill_existing_rows(conn, repeater_alias_map)
        conn.commit()

        inserted = conn.total_changes - before_changes
        return len(rows), inserted
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Нормализация событий MeshCore из SQLite в таблицу тепловой карты"
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help=f"Путь к SQLite БД (по умолчанию: {DEFAULT_DB_PATH})",
    )
    parser.add_argument(
        "--bucket-sec",
        type=int,
        default=DEFAULT_BUCKET_SEC,
        help="Размер временного окна для тепловой карты в секундах (по умолчанию: 300)",
    )
    parser.add_argument(
        "--observer-node",
        type=str,
        default=None,
        help="Имя узла-наблюдателя (например, Katrina_comp)",
    )
    parser.add_argument(
        "--observer-pubkey",
        type=str,
        default=None,
        help="Префикс или полный публичный ключ узла-наблюдателя",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Очистить heatmap_links и пересобрать заново из таблицы событий",
    )
    args = parser.parse_args()

    scanned, inserted = run_normalization(
        db_path=args.db,
        bucket_sec=args.bucket_sec,
        rebuild=args.rebuild,
        observer_node=args.observer_node,
        observer_pubkey_prefix=args.observer_pubkey,
    )
    print(f"Готово: просканировано новых событий={scanned}, добавлено замеров={inserted}, БД={args.db}")


if __name__ == "__main__":
    main()