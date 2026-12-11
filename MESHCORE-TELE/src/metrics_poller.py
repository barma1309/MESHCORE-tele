"""Периодический сбор метрик узла и телеметрии MeshCore."""

import asyncio
import json
import logging
import time
from typing import Any

from logger import log_op
from storage import TelemetryStorage

__version__ = "0.3.0"
__module_name__ = "metrics_poller"

DEFAULT_POLL_INTERVAL_SEC = 60.0


async def _call_optional_command(commands: Any, method_names: tuple[str, ...]) -> tuple[str | None, Any]:
    """Вызывает первый существующий метод из method_names на mc.commands."""
    if commands is None:
        return None, None
    for name in method_names:
        fn = getattr(commands, name, None)
        if callable(fn):
            res = fn()
            if asyncio.iscoroutine(res):
                res = await res
            return name, res
    return None, None


def _extract_payload(ev_or_dict: Any) -> Any:
    if ev_or_dict is None:
        return None
    if isinstance(ev_or_dict, dict):
        return ev_or_dict
    payload = getattr(ev_or_dict, "payload", None)
    if payload is not None:
        return payload
    return str(ev_or_dict)


def _extract_observer_info(
    mc: Any,
    observer_node: str | None = None,
    observer_pubkey_prefix: str | None = None,
) -> dict[str, str | None]:
    """Формирует идентификаторы узла-наблюдателя из mc.self_info или явных параметров."""
    info = dict(getattr(mc, "self_info", None) or {})
    raw_name = observer_node or info.get("name") or info.get("adv_name") or info.get("node_name")
    raw_key = (
        observer_pubkey_prefix
        or info.get("pubkey_prefix")
        or info.get("public_key")
        or info.get("pubkey")
        or info.get("adv_key")
    )
    key_prefix = str(raw_key).strip().lower()[:12] if raw_key else None
    node_name = str(raw_name).strip() if raw_name else None

    return {
        "node": node_name,
        "pubkey_prefix": key_prefix,
    }


async def collect_node_metrics_once(
    mc: Any,
    storage: TelemetryStorage,
    logger: logging.Logger,
    observer_node: str | None = None,
    observer_pubkey_prefix: str | None = None,
) -> dict[str, Any]:
    """Снимает доступную статистику ядра, радио и пакетов с текущего узла MeshCore."""
    t0 = time.monotonic()
    commands = getattr(mc, "commands", None)
    observer = _extract_observer_info(
        mc=mc,
        observer_node=observer_node,
        observer_pubkey_prefix=observer_pubkey_prefix,
    )

    core_method, core_raw = await _call_optional_command(
        commands, ("get_stats_core", "send_stats_core", "get_core_stats")
    )
    radio_method, radio_raw = await _call_optional_command(
        commands, ("get_stats_radio", "send_stats_radio", "get_radio_stats")
    )
    pkt_method, pkt_raw = await _call_optional_command(
        commands, ("get_stats_packets", "send_stats_packets", "get_packet_stats")
    )

    snapshot = {
        "ts_monotonic": round(time.monotonic(), 3),
        "observer": observer,
        "core": {"method": core_method, "data": _extract_payload(core_raw)} if core_method else None,
        "radio": {"method": radio_method, "data": _extract_payload(radio_raw)} if radio_method else None,
        "packets": {"method": pkt_method, "data": _extract_payload(pkt_raw)} if pkt_method else None,
        "contacts_count": len(getattr(mc, "contacts", None) or {}),
    }

    serialized = json.dumps(snapshot, ensure_ascii=False, default=str)
    dt_ms = (time.monotonic() - t0) * 1000
    obs_label = observer["node"] or observer["pubkey_prefix"] or "unknown"
    log_op(logger, "METRICS", f"[{obs_label}] Снимок метрик узла: {serialized}", "INFO", dt_ms)
    await storage.write_diag("INFO", "METRICS", serialized)
    return snapshot


async def poll_metrics_loop(
    mc_getter,
    storage: TelemetryStorage,
    logger: logging.Logger,
    interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
    observer_node: str | None = None,
    observer_pubkey_prefix: str | None = None,
) -> None:
    """Фоновый цикл периодического снятия метрик узла каждые interval_sec секунд."""
    obs_label = observer_node or observer_pubkey_prefix or "auto"
    log_op(
        logger,
        "METRICS",
        f"Запущен фоновый сбор метрик узла ({obs_label}, интервал={interval_sec:.0f} сек)",
        "INFO",
    )
    try:
        while True:
            mc = mc_getter()
            if mc is not None:
                try:
                    await collect_node_metrics_once(
                        mc=mc,
                        storage=storage,
                        logger=logger,
                        observer_node=observer_node,
                        observer_pubkey_prefix=observer_pubkey_prefix,
                    )
                except Exception as exc:
                    err_msg = f"Ошибка при сборе метрик: {type(exc).__name__}: {exc}"
                    log_op(logger, "METRICS", err_msg, "WARN")
                    await storage.write_diag("WARN", "METRICS", err_msg)
            await asyncio.sleep(interval_sec)
    except asyncio.CancelledError:
        log_op(logger, "METRICS", "Фоновый сбор метрик остановлен", "DEBUG")
        raise