"""Async MeshCore telemetry collector with wildcard subscription, auto-fetch, and port rescan."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from typing import Any, Callable

from config import Settings
from logger import log_op
from node_config_window import run_config_window
from storage import TelemetryStorage
from user_input_guard import sanitize_user_fields_in_payload

__version__ = "0.9.4"

try:
    from meshcore import MeshCore
except ImportError:  # pragma: no cover
    MeshCore = None  # type: ignore[assignment]

# Omit bulky raw hex/byte fields from verbose console event lines to keep logs readable
_NOISY_BINARY_KEYS = frozenset({"pkt_payload", "raw_hex", "crypted"})


def _resolve_event_name(event: Any) -> str:
    """Extract a readable event name from a MeshCore event object or dict."""
    ev_type = getattr(event, "type", None)
    if ev_type is not None:
        name = getattr(ev_type, "name", None)
        if name:
            return str(name)
        return str(ev_type)
    if isinstance(event, dict) and event.get("type"):
        return str(event["type"])
    return "UNKNOWN_EVENT"


def _format_event_full(event: Any) -> str:
    """Sanitize user text fields and format an event payload for logging."""
    payload = getattr(event, "payload", event)
    safe_payload = sanitize_user_fields_in_payload(payload)
    if isinstance(safe_payload, dict):
        cleaned = {k: v for k, v in safe_payload.items() if k not in _NOISY_BINARY_KEYS}
    else:
        cleaned = safe_payload
    try:
        return json.dumps(cleaned, ensure_ascii=False, default=str)
    except Exception:
        return repr(cleaned)


def _unsubscribe_safe(mc: Any, subscription: Any, logger: Any) -> None:
    """Unsubscribe an event listener safely across MeshCore client versions."""
    if mc is None or subscription is None:
        return
    for method_name in ("unsubscribe", "remove_listener", "off"):
        fn = getattr(mc, method_name, None)
        if callable(fn):
            try:
                fn(subscription)
                log_op(
                    logger,
                    "SUBSCRIBE",
                    f"Removed subscription via {method_name}",
                    "DEBUG",
                    method=method_name,
                )
            except Exception as exc:
                log_op(
                    logger,
                    "SUBSCRIBE",
                    f"Failed to unsubscribe via {method_name}: {exc}",
                    "WARN",
                    method=method_name,
                    error=str(exc),
                )
            break


async def _disconnect_safe(mc: Any, logger: Any) -> None:
    """Stop auto message fetching if running and close the MeshCore serial session."""
    if mc is None:
        return
    t0 = time.perf_counter()
    stop_fetch = getattr(mc, "stop_auto_message_fetching", None)
    if callable(stop_fetch):
        with contextlib.suppress(Exception):
            res = stop_fetch()
            if asyncio.iscoroutine(res):
                await res

    for method_name in ("disconnect", "close"):
        fn = getattr(mc, method_name, None)
        if callable(fn):
            try:
                res = fn()
                if asyncio.iscoroutine(res):
                    await res
                log_op(
                    logger,
                    "SESSION",
                    f"Closed session via {method_name}",
                    "INFO",
                    started_at=t0,
                    method=method_name,
                )
            except Exception as exc:
                log_op(
                    logger,
                    "SESSION",
                    f"Error closing session via {method_name}: {exc}",
                    "WARN",
                    started_at=t0,
                    method=method_name,
                    error=str(exc),
                )
            break


async def _enable_auto_message_fetching(mc: Any, logger: Any) -> None:
    """Enable automatic background message draining from a Companion node."""
    fn = getattr(mc, "start_auto_message_fetching", None)
    if not callable(fn):
        log_op(
            logger,
            "FETCH",
            "start_auto_message_fetching is not available on this MeshCore client",
            "WARN",
        )
        return
    try:
        res = fn()
        if asyncio.iscoroutine(res):
            await res
        log_op(
            logger,
            "FETCH",
            "Enabled automatic incoming message fetching",
            "INFO",
        )
    except Exception as exc:
        log_op(
            logger,
            "FETCH",
            f"Failed to start auto message fetching: {exc}",
            "WARN",
            error=str(exc),
        )


def _attach_wildcard_subscription(
    mc: Any,
    storage: TelemetryStorage,
    logger: Any,
    disconnect_event: asyncio.Event,
) -> Any:
    """Subscribe once to all MeshCore events via `mc.subscribe(None, handler)`."""

    async def _on_any_event(event: Any) -> None:
        event_name = _resolve_event_name(event)
        full_payload = _format_event_full(event)

        if event_name == "DISCONNECTED":
            log_op(
                logger,
                "EVENT",
                f"Received DISCONNECTED event: {full_payload}",
                "WARN",
                event_name=event_name,
            )
            disconnect_event.set()
        else:
            log_op(
                logger,
                "EVENT",
                f"Event {event_name} -> {full_payload}",
                "INFO",
                event_name=event_name,
            )

        try:
            await storage.record_event(event_name=event_name, event=event)
        except Exception as exc:
            log_op(
                logger,
                "STORAGE",
                f"Failed to store event {event_name}: {exc}",
                "ERROR",
                event_name=event_name,
                error=str(exc),
            )

    sub = mc.subscribe(None, _on_any_event)
    log_op(
        logger,
        "SUBSCRIBE",
        "Attached single wildcard subscription mc.subscribe(None, handler)",
        "INFO",
    )
    return sub


async def _default_create_meshcore(port: str, baudrate: int, logger: Any) -> Any | None:
    """Open a serial connection to a MeshCore node using `MeshCore.create_serial`."""
    t0 = time.perf_counter()
    if MeshCore is None:
        log_op(
            logger,
            "CONNECT",
            "meshcore package is not installed in this environment",
            "ERROR",
            started_at=t0,
            port=port,
            baudrate=baudrate,
        )
        raise RuntimeError("meshcore package is not installed")
    create_serial = getattr(MeshCore, "create_serial", None)
    if not callable(create_serial):
        log_op(
            logger,
            "CONNECT",
            "MeshCore.create_serial is unavailable",
            "ERROR",
            started_at=t0,
            port=port,
            baudrate=baudrate,
        )
        raise RuntimeError("MeshCore.create_serial is unavailable")

    log_op(
        logger,
        "CONNECT",
        f"Connecting to {port} @ {baudrate}...",
        "INFO",
        port=port,
        baudrate=baudrate,
    )
    try:
        mc = await create_serial(port, baudrate=baudrate)
        if mc is not None:
            log_op(
                logger,
                "CONNECT",
                f"Connected to {port}",
                "INFO",
                started_at=t0,
                port=port,
                baudrate=baudrate,
            )
        else:
            log_op(
                logger,
                "CONNECT",
                f"create_serial returned None for {port}",
                "WARN",
                started_at=t0,
                port=port,
                baudrate=baudrate,
            )
        return mc
    except Exception as exc:
        log_op(
            logger,
            "CONNECT",
            f"Connection to {port} failed: {exc}",
            "WARN",
            started_at=t0,
            port=port,
            baudrate=baudrate,
            error=str(exc),
        )
        return None


async def _default_select_port(preferred_port: str | None, logger: Any) -> str | None:
    """Scan available serial ports and pick `preferred_port` if present or the first port."""
    t0 = time.perf_counter()
    try:
        from serial.tools import list_ports  # type: ignore[import-not-found]
    except ImportError:
        log_op(
            logger,
            "PORT_SCAN",
            "pyserial is unavailable; keeping preferred port",
            "WARN",
            started_at=t0,
            preferred_port=preferred_port,
        )
        return preferred_port

    ports_info = list(list_ports.comports())
    ports = [p.device for p in ports_info if getattr(p, "device", None)]
    details = [f"{p.device} ({p.description})" for p in ports_info if getattr(p, "device", None)]
    log_op(
        logger,
        "PORT_SCAN",
        f"Discovered serial ports: {details}",
        "INFO",
        started_at=t0,
        preferred_port=preferred_port,
        found_ports=ports,
    )
    if not ports:
        return None
    if preferred_port and preferred_port in ports:
        return preferred_port
    return ports[0]


async def _connect_with_retry_and_rescan(
    initial_port: str,
    baudrate: int,
    retry_delay_sec: float,
    stop_event: asyncio.Event,
    logger: Any,
    select_port_fn: Callable[..., Any],
    create_mc_fn: Callable[..., Any],
) -> tuple[Any | None, str]:
    """
    Retry serial connection until a session is established or `stop_event` is set.
    If the active port fails, rescan available ports and switch if a different port appears.
    """
    current_port = initial_port
    attempt = 0

    while not stop_event.is_set():
        attempt += 1
        t0 = time.perf_counter()
        log_op(
            logger,
            "RECONNECT",
            f"Connection attempt #{attempt} on {current_port}",
            "INFO",
            attempt=attempt,
            port=current_port,
        )

        mc = await create_mc_fn(current_port, baudrate, logger)
        if mc is not None:
            log_op(
                logger,
                "RECONNECT",
                f"Connected on attempt #{attempt} via {current_port}",
                "INFO",
                started_at=t0,
                attempt=attempt,
                port=current_port,
            )
            return mc, current_port

        scanned_port = await select_port_fn(preferred_port=current_port, logger=logger)
        if scanned_port and scanned_port != current_port:
            log_op(
                logger,
                "RECONNECT",
                f"Port changed: {current_port} -> {scanned_port}; retrying immediately",
                "INFO",
                attempt=attempt,
                old_port=current_port,
                new_port=scanned_port,
            )
            current_port = scanned_port
            mc = await create_mc_fn(current_port, baudrate, logger)
            if mc is not None:
                log_op(
                    logger,
                    "RECONNECT",
                    f"Connected after port switch to {current_port}",
                    "INFO",
                    started_at=t0,
                    attempt=attempt,
                    port=current_port,
                )
                return mc, current_port
        elif scanned_port:
            current_port = scanned_port

        log_op(
            logger,
            "RECONNECT",
            f"Attempt #{attempt} failed; next retry in {retry_delay_sec}s",
            "WARN",
            started_at=t0,
            attempt=attempt,
            port=current_port,
            retry_delay_sec=retry_delay_sec,
        )

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=retry_delay_sec)
            break
        except asyncio.TimeoutError:
            continue

    return None, current_port


async def _metrics_loop(
    mc_getter: Callable[[], Any],
    reconnecting_event: asyncio.Event,
    stop_event: asyncio.Event,
    interval_sec: float,
    logger: Any,
) -> None:
    """Periodically query device info and radio/core/packet stats while a session is active."""
    log_op(
        logger,
        "METRICS",
        f"Started background metrics polling loop (interval {interval_sec}s)",
        "INFO",
        interval_sec=interval_sec,
    )
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_sec)
            break
        except asyncio.TimeoutError:
            pass

        if stop_event.is_set() or reconnecting_event.is_set():
            log_op(
                logger,
                "METRICS",
                "Skipping metrics poll: shutdown or reconnect in progress",
                "DEBUG",
            )
            continue

        mc = mc_getter()
        if mc is None or reconnecting_event.is_set():
            log_op(
                logger,
                "METRICS",
                "Skipping metrics poll: no active session",
                "DEBUG",
            )
            continue

        commands = getattr(mc, "commands", None)
        if commands is None:
            log_op(logger, "METRICS", "MeshCore session has no `commands` attribute", "WARN")
            continue

        t0 = time.perf_counter()
        called_any = False
        for method_name in (
            "send_device_query",
            "get_stats_core",
            "get_stats_radio",
            "get_stats_packets",
        ):
            if stop_event.is_set() or reconnecting_event.is_set():
                break
            fn = getattr(commands, method_name, None)
            if callable(fn):
                called_any = True
                m_t0 = time.perf_counter()
                try:
                    res = fn()
                    if asyncio.iscoroutine(res):
                        res = await res
                    res_preview = _format_event_full(res) if res is not None else "None"
                    log_op(
                        logger,
                        "METRICS",
                        f"Command {method_name} -> {res_preview}",
                        "INFO",
                        started_at=m_t0,
                        method=method_name,
                    )
                except Exception as exc:
                    log_op(
                        logger,
                        "METRICS",
                        f"Command {method_name} failed: {exc}",
                        "WARN",
                        started_at=m_t0,
                        method=method_name,
                        error=str(exc),
                    )

        if called_any:
            log_op(logger, "METRICS", "Completed metrics polling cycle", "INFO", started_at=t0)

    log_op(logger, "METRICS", "Stopped background metrics polling loop", "INFO")


async def run_collector(
    settings: Settings | None = None,
    no_config_window: bool = False,
    storage: TelemetryStorage | None = None,
    logger: Any = None,
    select_port_fn: Callable[..., Any] | None = None,
    create_mc_fn: Callable[..., Any] | None = None,
) -> None:
    """Run the main event collection, polling, and automatic reconnection loop."""
    t_start = time.perf_counter()
    cfg = settings or Settings.from_env()
    select_port = select_port_fn or _default_select_port
    create_mc = create_mc_fn or _default_create_meshcore

    log_op(
        logger,
        "COLLECTOR",
        f"Starting collector: port={cfg.port}, baudrate={cfg.baudrate}, db={cfg.db_path}",
        "INFO",
        port=cfg.port,
        baudrate=cfg.baudrate,
        db_path=cfg.db_path,
        metrics_interval_sec=cfg.metrics_interval_sec,
    )

    own_storage = storage is None
    active_storage = storage or TelemetryStorage(cfg.db_path)
    await active_storage.initialize()
    log_op(
        logger,
        "STORAGE",
        f"Storage initialized: {active_storage.db_path}",
        "INFO",
        db_path=str(active_storage.db_path),
    )

    active_port = cfg.port
    mc: Any | None = None
    subscription: Any | None = None
    first_session = True

    stop_event = asyncio.Event()
    disconnect_event = asyncio.Event()
    reconnecting_event = asyncio.Event()

    def _get_mc() -> Any:
        if reconnecting_event.is_set():
            return None
        return mc

    metrics_task = asyncio.create_task(
        _metrics_loop(
            mc_getter=_get_mc,
            reconnecting_event=reconnecting_event,
            stop_event=stop_event,
            interval_sec=cfg.metrics_interval_sec,
            logger=logger,
        )
    )

    try:
        while not stop_event.is_set():
            reconnecting_event.set()
            disconnect_event.clear()

            mc, active_port = await _connect_with_retry_and_rescan(
                initial_port=active_port,
                baudrate=cfg.baudrate,
                retry_delay_sec=cfg.reconnect_delay_sec,
                stop_event=stop_event,
                logger=logger,
                select_port_fn=select_port,
                create_mc_fn=create_mc,
            )

            if mc is None or stop_event.is_set():
                break

            subscription = _attach_wildcard_subscription(
                mc=mc,
                storage=active_storage,
                logger=logger,
                disconnect_event=disconnect_event,
            )
            await _enable_auto_message_fetching(mc=mc, logger=logger)
            reconnecting_event.clear()

            if first_session:
                first_session = False
                await run_config_window(
                    mc=mc,
                    logger=logger,
                    timeout_sec=cfg.config_window_timeout_sec,
                    no_config_window_flag=no_config_window,
                    enabled_from_settings=cfg.config_window_enabled,
                )

            log_op(
                logger,
                "SESSION",
                f"Session active on {active_port}; waiting for events or disconnect",
                "INFO",
                port=active_port,
            )
            disc_waiter = asyncio.create_task(disconnect_event.wait())
            stop_waiter = asyncio.create_task(stop_event.wait())
            try:
                await asyncio.wait(
                    {disc_waiter, stop_waiter},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for task in (disc_waiter, stop_waiter):
                    if not task.done():
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await task

                reconnecting_event.set()
                _unsubscribe_safe(mc=mc, subscription=subscription, logger=logger)
                subscription = None
                await _disconnect_safe(mc=mc, logger=logger)
                mc = None

            if stop_event.is_set():
                break

            log_op(
                logger,
                "RECONNECT",
                f"Session ended; sleeping {cfg.reconnect_delay_sec}s before reconnect",
                "WARN",
                port=active_port,
                delay_sec=cfg.reconnect_delay_sec,
            )
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=cfg.reconnect_delay_sec)
    finally:
        log_op(logger, "SHUTDOWN", "Shutting down collector", "INFO", started_at=t_start)
        stop_event.set()
        reconnecting_event.set()
        metrics_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await metrics_task
        _unsubscribe_safe(mc=mc, subscription=subscription, logger=logger)
        await _disconnect_safe(mc=mc, logger=logger)
        if own_storage:
            await active_storage.close()
            log_op(logger, "STORAGE", "Storage closed", "INFO", started_at=t_start)