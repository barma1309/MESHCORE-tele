"""Сбор событий MeshCore через последовательный порт и запись в хранилище."""

import asyncio
import inspect
import logging
import signal
import time
from meshcore import EventType, MeshCore

from logger import log_op
from metrics_poller import DEFAULT_POLL_INTERVAL_SEC, poll_metrics_loop
from node_config_window import maybe_configure_node_window
from serial_diag import print_and_log_device_summary
from storage import TelemetryStorage

__version__ = "0.6.7"
__module_name__ = "collector"

MAX_ATTEMPTS = 2
RETRY_DELAY_SEC = 3.0
STARTUP_ADVERT_DELAY_SEC = 60.0
BETWEEN_ADVERTS_DELAY_SEC = 10.0
RECONNECT_BACKOFF_SEC = 3.0
TARGET_TX_POWER_DBM = 15


async def _apply_tx_power_if_needed(
    mc: MeshCore,
    storage: TelemetryStorage,
    logger: logging.Logger,
    target_dbm: int = TARGET_TX_POWER_DBM,
) -> None:
    """Устанавливает мощность TX в target_dbm (по умолчанию 15 dBm), если отличается от текущей."""
    info = dict(getattr(mc, "self_info", None) or {})
    cur_tx = info.get("tx_power")
    if cur_tx is not None and int(cur_tx) == int(target_dbm):
        log_op(
            logger,
            "TX_POWER",
            f"Мощность TX уже равна {target_dbm} dBm",
            "DEBUG",
        )
        return

    commands = getattr(mc, "commands", None)
    if commands is None:
        log_op(logger, "TX_POWER", "Объект mc.commands недоступен; TX power не изменён", "WARN")
        return

    setter = None
    setter_name = ""
    for candidate in ("set_tx_power", "set_tx_pwr", "set_txpower"):
        if hasattr(commands, candidate) and callable(getattr(commands, candidate)):
            setter = getattr(commands, candidate)
            setter_name = candidate
            break

    if setter is None:
        warn_msg = (
            f"В mc.commands не найден метод установки TX power (текущее={cur_tx} dBm); "
            f"целевое значение {target_dbm} dBm нужно задать вручную"
        )
        log_op(logger, "TX_POWER", warn_msg, "WARN")
        await storage.write_diag("WARN", "TX_POWER", warn_msg)
        return

    try:
        res = setter(int(target_dbm))
        if asyncio.iscoroutine(res):
            res = await res
        msg = f"{setter_name}({target_dbm}) -> {res} (было {cur_tx} dBm)"
        log_op(logger, "TX_POWER", msg, "INFO")
        await storage.write_diag("INFO", "TX_POWER", msg)
    except Exception as exc:
        err_msg = f"Ошибка при установке TX power={target_dbm} dBm через {setter_name}: {type(exc).__name__}: {exc}"
        log_op(logger, "TX_POWER", err_msg, "WARN")
        await storage.write_diag("WARN", "TX_POWER", err_msg)


async def _try_create_meshcore(
    port: str,
    baudrate: int,
    storage: TelemetryStorage,
    logger: logging.Logger,
) -> MeshCore | None:
    """Пробует создать экземпляр MeshCore (до 2 попыток с паузой 3 сек)."""
    try:
        sig_str = str(inspect.signature(MeshCore.create_serial))
    except Exception:
        sig_str = "<unknown>"

    for attempt in range(1, MAX_ATTEMPTS + 1):
        t_mc = time.monotonic()
        log_op(
            logger,
            "MESHCORE:CREATE",
            f"Попытка [{attempt}/{MAX_ATTEMPTS}] MeshCore.create_serial({port!r}, {baudrate}) | sig={sig_str}",
            "INFO",
        )
        try:
            mc = await MeshCore.create_serial(port, baudrate, debug=True)
            dt_mc = (time.monotonic() - t_mc) * 1000
            if mc is not None:
                log_op(
                    logger,
                    "MESHCORE:CREATE",
                    f"Попытка [{attempt}/{MAX_ATTEMPTS}] успешна: {type(mc).__name__}",
                    "INFO",
                    dt_mc,
                )
                await storage.write_diag(
                    "INFO",
                    "MESHCORE:CREATE",
                    f"Подключено к {port} (попытка {attempt}/{MAX_ATTEMPTS})",
                )
                return mc

            err_msg = (
                f"Попытка [{attempt}/{MAX_ATTEMPTS}] MeshCore.create_serial({port!r}, {baudrate}) вернул None"
            )
            log_op(logger, "MESHCORE:CREATE", err_msg, "ERROR", dt_mc)
            await storage.write_diag("ERROR", "MESHCORE:CREATE", err_msg)

        except Exception as exc:
            dt_mc = (time.monotonic() - t_mc) * 1000
            err_msg = (
                f"Попытка [{attempt}/{MAX_ATTEMPTS}] исключение в MeshCore.create_serial: "
                f"{type(exc).__name__}: {exc}"
            )
            log_op(logger, "MESHCORE:CREATE", err_msg, "ERROR", dt_mc)
            await storage.write_diag("ERROR", "MESHCORE:CREATE", err_msg)

        if attempt < MAX_ATTEMPTS:
            log_op(
                logger,
                "MESHCORE:RETRY",
                f"Повторная попытка создания MeshCore через {RETRY_DELAY_SEC:.0f} сек...",
                "WARN",
            )
            await storage.write_diag(
                "WARN",
                "MESHCORE:RETRY",
                f"Повтор создания MeshCore через {RETRY_DELAY_SEC:.0f} сек (попытка {attempt + 1}/{MAX_ATTEMPTS})",
            )
            await asyncio.sleep(RETRY_DELAY_SEC)

    return None


async def _log_summary_safe(
    mc: MeshCore,
    port: str,
    baudrate: int,
    storage: TelemetryStorage,
    logger: logging.Logger,
) -> None:
    """Безопасно выводит сводку устройства и пишет её кратко в диагностику SQLite."""
    try:
        summary = await print_and_log_device_summary(
            mc=mc,
            port=port,
            baudrate=baudrate,
            logger=logger,
        )
        await storage.write_diag(
            "INFO",
            "DEVICE_INFO",
            f"name={summary.get('name')} mode={summary.get('mode')} "
            f"fw={summary.get('firmware_version')} radio={summary.get('radio')}",
        )
    except Exception as exc:
        err_msg = f"Ошибка при формировании сводки устройства: {type(exc).__name__}: {exc}"
        log_op(logger, "DEVICE_INFO", err_msg, "WARN")
        await storage.write_diag("WARN", "DEVICE_INFO", err_msg)


def _make_event_handler(
    ev_name: str,
    storage: TelemetryStorage,
    logger: logging.Logger,
    disconnect_event: asyncio.Event | None = None,
):
    """Создаёт корутину-обработчик для конкретного типа события MeshCore."""

    async def _handler(event) -> None:
        try:
            await storage.write_event(ev_name, event)
        except Exception as handler_exc:
            log_op(
                logger,
                "MESHCORE:EVENT_ERR",
                f"Ошибка записи события {ev_name}: {type(handler_exc).__name__}: {handler_exc}",
                "ERROR",
            )
        if ev_name == "DISCONNECTED" and disconnect_event is not None:
            log_op(
                logger,
                "MESHCORE:DISCONNECTED",
                "Зафиксирован разрыв соединения DISCONNECTED — инициирую переподключение",
                "WARN",
            )
            disconnect_event.set()

    return _handler


async def _cleanup_session(
    mc: MeshCore | None,
    subscriptions: list,
    storage: TelemetryStorage,
    logger: logging.Logger,
) -> None:
    """Аккуратно останавливает fetching, снимает подписки и закрывает соединение mc."""
    if mc is None:
        return

    log_op(logger, "SHUTDOWN", "Останавливаю auto_message_fetching...", "DEBUG")
    try:
        await mc.stop_auto_message_fetching()
    except Exception as exc:
        err_msg = f"Ошибка при остановке fetching: {type(exc).__name__}: {exc}"
        log_op(logger, "SHUTDOWN", err_msg, "DEBUG")

    log_op(logger, "SHUTDOWN", f"Снимаю подписки ({len(subscriptions)} шт.)...", "DEBUG")
    for sub in subscriptions:
        try:
            sub.unsubscribe()
        except Exception:
            pass

    log_op(logger, "SHUTDOWN", "Закрываю соединение MeshCore...", "DEBUG")
    try:
        await mc.disconnect()
    except Exception as exc:
        err_msg = f"Ошибка при disconnect(): {type(exc).__name__}: {exc}"
        log_op(logger, "SHUTDOWN", err_msg, "DEBUG")


async def _try_subscribe_and_start(
    mc: MeshCore,
    storage: TelemetryStorage,
    logger: logging.Logger,
    disconnect_event: asyncio.Event | None = None,
) -> list:
    """Оформляет подписки и запускает start_auto_message_fetching (до 2 попыток с паузой 3 сек)."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        subscriptions = []
        t_step = time.monotonic()
        log_op(
            logger,
            "MESHCORE:START",
            f"Попытка [{attempt}/{MAX_ATTEMPTS}] подписки и запуск автополучения сообщений",
            "INFO",
        )
        try:
            for ev_type in EventType:
                handler = _make_event_handler(ev_type.name, storage, logger, disconnect_event)
                sub = mc.subscribe(ev_type, handler)
                subscriptions.append(sub)

            log_op(
                logger,
                "MESHCORE:SUB",
                f"Подписок оформлено: {len(subscriptions)}",
                "DEBUG",
            )

            await mc.start_auto_message_fetching()
            dt_step = (time.monotonic() - t_step) * 1000
            log_op(
                logger,
                "MESHCORE:FETCH",
                "Приём сообщений активен. Нажмите Ctrl+C для выхода.",
                "INFO",
                dt_step,
            )
            await storage.write_diag(
                "INFO",
                "MESHCORE:FETCH",
                f"Сбор событий запущен (попытка {attempt}/{MAX_ATTEMPTS})",
            )
            return subscriptions

        except Exception as exc:
            dt_step = (time.monotonic() - t_step) * 1000
            err_msg = (
                f"Попытка [{attempt}/{MAX_ATTEMPTS}] ошибка подписки/запуска fetching: "
                f"{type(exc).__name__}: {exc}"
            )
            log_op(logger, "MESHCORE:START", err_msg, "ERROR", dt_step)
            await storage.write_diag("ERROR", "MESHCORE:START", err_msg)

            for sub in subscriptions:
                try:
                    sub.unsubscribe()
                except Exception:
                    pass

        if attempt < MAX_ATTEMPTS:
            log_op(
                logger,
                "MESHCORE:RETRY",
                f"Повторная попытка подписки/запуска через {RETRY_DELAY_SEC:.0f} сек...",
                "WARN",
            )
            await storage.write_diag(
                "WARN",
                "MESHCORE:RETRY",
                f"Повтор подписки/запуска через {RETRY_DELAY_SEC:.0f} сек (попытка {attempt + 1}/{MAX_ATTEMPTS})",
            )
            await asyncio.sleep(RETRY_DELAY_SEC)

    return []


async def _send_startup_adverts(
    mc_getter,
    storage: TelemetryStorage,
    logger: logging.Logger,
    initial_delay_sec: float = STARTUP_ADVERT_DELAY_SEC,
    between_adverts_sec: float = BETWEEN_ADVERTS_DELAY_SEC,
) -> None:
    """Через initial_delay_sec после запуска отправляет zero-hop advert, затем flood advert."""
    try:
        log_op(
            logger,
            "ADVERT",
            f"Запланирована отправка zero-hop advert через {initial_delay_sec:.0f} сек и flood advert ещё через {between_adverts_sec:.0f} сек",
            "DEBUG",
        )
        await asyncio.sleep(initial_delay_sec)

        mc = mc_getter()
        commands = getattr(mc, "commands", None) if mc is not None else None
        if commands is None or not hasattr(commands, "send_advert"):
            warn_msg = "Команда send_advert недоступна в mc.commands; стартовые advert пропущены"
            log_op(logger, "ADVERT", warn_msg, "WARN")
            await storage.write_diag("WARN", "ADVERT", warn_msg)
            return

        try:
            res_zh = await commands.send_advert(flood=False)
            log_op(logger, "ADVERT", f"Zero-hop advert отправлен -> {res_zh}", "INFO")
            await storage.write_diag("INFO", "ADVERT", f"Zero-hop advert отправлен: {res_zh}")
        except Exception as exc:
            err_msg = f"Ошибка при отправке zero-hop advert: {type(exc).__name__}: {exc}"
            log_op(logger, "ADVERT", err_msg, "WARN")
            await storage.write_diag("WARN", "ADVERT", err_msg)

        if between_adverts_sec > 0:
            await asyncio.sleep(between_adverts_sec)

        mc = mc_getter()
        commands = getattr(mc, "commands", None) if mc is not None else None
        if commands is None or not hasattr(commands, "send_advert"):
            return

        try:
            res_fl = await commands.send_advert(flood=True)
            log_op(logger, "ADVERT", f"Flood advert отправлен -> {res_fl}", "INFO")
            await storage.write_diag("INFO", "ADVERT", f"Flood advert отправлен: {res_fl}")
        except Exception as exc:
            err_msg = f"Ошибка при отправке flood advert: {type(exc).__name__}: {exc}"
            log_op(logger, "ADVERT", err_msg, "WARN")
            await storage.write_diag("WARN", "ADVERT", err_msg)

    except asyncio.CancelledError:
        log_op(logger, "ADVERT", "Отложенная отправка advert отменена при завершении", "DEBUG")
        raise


async def run_collector(
    port: str,
    baudrate: int,
    storage: TelemetryStorage,
    logger: logging.Logger,
) -> None:
    """Подключается к MeshCore, задаёт TX power, даёт окно настройки, запускает сбор, advert и метрики."""
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
            log_op(logger, "SIGNALS", f"Назначен обработчик {sig.name}", "TRACE")
        except NotImplementedError:
            log_op(logger, "SIGNALS", f"Сигнал {sig.name} не поддерживается здесь", "TRACE")
        except Exception as exc:
            log_op(
                logger,
                "SIGNALS",
                f"Не удалось назначить обработчик {sig.name}: {type(exc).__name__}: {exc}",
                "WARN",
            )

    mc = await _try_create_meshcore(port, baudrate, storage, logger)
    if mc is None:
        msg = "Не удалось создать экземпляр MeshCore после всех попыток. Завершаю collector без падения."
        log_op(logger, "MESHCORE:CREATE", msg, "ERROR")
        await storage.write_diag("ERROR", "MESHCORE:CREATE", msg)
        return

    await _apply_tx_power_if_needed(mc, storage, logger, TARGET_TX_POWER_DBM)
    await _log_summary_safe(mc, port, baudrate, storage, logger)

    rebooted = False
    try:
        rebooted = await maybe_configure_node_window(
            mc=mc,
            port=port,
            baudrate=baudrate,
            storage=storage,
            logger=logger,
            window_sec=30.0,
        )
    except Exception as exc:
        err_msg = f"Ошибка в окне настройки устройства: {type(exc).__name__}: {exc}"
        log_op(logger, "NODE_CFG", err_msg, "WARN")
        await storage.write_diag("WARN", "NODE_CFG", err_msg)

    if rebooted:
        log_op(
            logger,
            "MESHCORE:RECONNECT",
            f"Переподключаю MeshCore после перезагрузки на {port}...",
            "INFO",
        )
        mc = await _try_create_meshcore(port, baudrate, storage, logger)
        if mc is None:
            msg = "Не удалось переподключиться к MeshCore после перезагрузки узла."
            log_op(logger, "MESHCORE:RECONNECT", msg, "ERROR")
            await storage.write_diag("ERROR", "MESHCORE:RECONNECT", msg)
            return
        await _apply_tx_power_if_needed(mc, storage, logger, TARGET_TX_POWER_DBM)
        await _log_summary_safe(mc, port, baudrate, storage, logger)

    subscriptions: list = []
    disconnect_event = asyncio.Event()
    advert_task: asyncio.Task | None = None
    metrics_task: asyncio.Task | None = None

    try:
        subscriptions = await _try_subscribe_and_start(mc, storage, logger, disconnect_event)
        if not subscriptions:
            msg = "Не удалось оформить подписки или запустить приём сообщений после всех попыток."
            log_op(logger, "MESHCORE:START", msg, "ERROR")
            await storage.write_diag("ERROR", "MESHCORE:START", msg)
            return

        advert_task = asyncio.create_task(
            _send_startup_adverts(
                mc_getter=lambda: mc,
                storage=storage,
                logger=logger,
                initial_delay_sec=STARTUP_ADVERT_DELAY_SEC,
                between_adverts_sec=BETWEEN_ADVERTS_DELAY_SEC,
            )
        )
        metrics_task = asyncio.create_task(
            poll_metrics_loop(
                mc_getter=lambda: mc,
                storage=storage,
                logger=logger,
                interval_sec=DEFAULT_POLL_INTERVAL_SEC,
            )
        )

        while not stop_event.is_set():
            stop_wait = asyncio.create_task(stop_event.wait())
            disc_wait = asyncio.create_task(disconnect_event.wait())
            done, pending = await asyncio.wait(
                {stop_wait, disc_wait},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

            if stop_event.is_set():
                log_op(logger, "LOOP", "Получен сигнал завершения", "INFO")
                break

            if disconnect_event.is_set():
                disconnect_event.clear()
                log_op(
                    logger,
                    "MESHCORE:RECONNECT",
                    f"Восстанавливаю соединение с {port} через {RECONNECT_BACKOFF_SEC:.1f} сек...",
                    "WARN",
                )
                await storage.write_diag(
                    "WARN",
                    "MESHCORE:RECONNECT",
                    f"Потеря связи с {port}, переподключение через {RECONNECT_BACKOFF_SEC:.1f} сек",
                )
                await _cleanup_session(mc, subscriptions, storage, logger)
                subscriptions = []
                mc = None

                await asyncio.sleep(RECONNECT_BACKOFF_SEC)
                if stop_event.is_set():
                    break

                mc = await _try_create_meshcore(port, baudrate, storage, logger)
                if mc is None:
                    log_op(
                        logger,
                        "MESHCORE:RECONNECT",
                        "Повторное подключение к MeshCore не удалось; продолжу ожидание/попытки",
                        "WARN",
                    )
                    continue

                await _apply_tx_power_if_needed(mc, storage, logger, TARGET_TX_POWER_DBM)
                subscriptions = await _try_subscribe_and_start(mc, storage, logger, disconnect_event)
                if not subscriptions:
                    log_op(
                        logger,
                        "MESHCORE:RECONNECT",
                        "Не удалось перезапустить подписки после переподключения",
                        "WARN",
                    )

    except asyncio.CancelledError:
        log_op(logger, "LOOP", "Задача collector отменена", "WARN")
        await storage.write_diag("WARN", "LOOP", "Задача collector отменена")

    except Exception as exc:
        err_msg = f"Необработанная ошибка в цикле collector: {type(exc).__name__}: {exc}"
        log_op(logger, "LOOP", err_msg, "ERROR")
        await storage.write_diag("ERROR", "LOOP", err_msg)

    finally:
        t_stop = time.monotonic()

        for bg_task in (advert_task, metrics_task):
            if bg_task is not None and not bg_task.done():
                bg_task.cancel()
                try:
                    await bg_task
                except asyncio.CancelledError:
                    pass

        await _cleanup_session(mc, subscriptions, storage, logger)

        await storage.write_diag("INFO", "SHUTDOWN", "Завершение работы выполнено")
        log_op(
            logger,
            "SHUTDOWN",
            "Завершение работы выполнено",
            "INFO",
            (time.monotonic() - t_stop) * 1000,
        )