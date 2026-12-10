"""Сбор событий MeshCore через последовательный порт и запись в хранилище."""

import asyncio
import inspect
import logging
import signal
import time
from meshcore import EventType, MeshCore

from logger import log_op
from storage import TelemetryStorage

__version__ = "0.6.0"
__module_name__ = "collector"

MAX_ATTEMPTS = 2
RETRY_DELAY_SEC = 3.0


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


async def _try_subscribe_and_start(
    mc: MeshCore,
    storage: TelemetryStorage,
    logger: logging.Logger,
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
                async def _handler(event, name=ev_type.name) -> None:
                    try:
                        await storage.write_event(name, event)
                    except Exception as handler_exc:
                        log_op(
                            logger,
                            "MESHCORE:EVENT_ERR",
                            f"Ошибка записи события {name}: {type(handler_exc).__name__}: {handler_exc}",
                            "ERROR",
                        )

                sub = mc.subscribe(ev_type, _handler)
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


async def run_collector(
    port: str,
    baudrate: int,
    storage: TelemetryStorage,
    logger: logging.Logger,
) -> None:
    """Подключается к MeshCore, подписывается на события и ждёт сигнал остановки."""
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

    subscriptions: list = []
    try:
        subscriptions = await _try_subscribe_and_start(mc, storage, logger)
        if not subscriptions:
            msg = "Не удалось оформить подписки или запустить приём сообщений после всех попыток."
            log_op(logger, "MESHCORE:START", msg, "ERROR")
            await storage.write_diag("ERROR", "MESHCORE:START", msg)
            return

        await stop_event.wait()
        log_op(logger, "LOOP", "Получен сигнал завершения", "INFO")

    except asyncio.CancelledError:
        log_op(logger, "LOOP", "Задача collector отменена", "WARN")
        await storage.write_diag("WARN", "LOOP", "Задача collector отменена")

    except Exception as exc:
        err_msg = f"Необработанная ошибка в цикле collector: {type(exc).__name__}: {exc}"
        log_op(logger, "LOOP", err_msg, "ERROR")
        await storage.write_diag("ERROR", "LOOP", err_msg)

    finally:
        t_stop = time.monotonic()
        if mc is not None:
            log_op(logger, "SHUTDOWN", "Останавливаю auto_message_fetching...", "DEBUG")
            try:
                await mc.stop_auto_message_fetching()
            except Exception as exc:
                err_msg = f"Ошибка при остановке fetching: {type(exc).__name__}: {exc}"
                log_op(logger, "SHUTDOWN", err_msg, "WARN")
                await storage.write_diag("WARN", "SHUTDOWN", err_msg)

            log_op(logger, "SHUTDOWN", f"Снимаю подписки ({len(subscriptions)} шт.)...", "DEBUG")
            for sub in subscriptions:
                try:
                    sub.unsubscribe()
                except Exception as exc:
                    err_msg = f"Ошибка при отписке: {type(exc).__name__}: {exc}"
                    log_op(logger, "SHUTDOWN", err_msg, "WARN")
                    await storage.write_diag("WARN", "SHUTDOWN", err_msg)

            log_op(logger, "SHUTDOWN", "Закрываю соединение MeshCore...", "DEBUG")
            try:
                await mc.disconnect()
            except Exception as exc:
                err_msg = f"Ошибка при disconnect(): {type(exc).__name__}: {exc}"
                log_op(logger, "SHUTDOWN", err_msg, "WARN")
                await storage.write_diag("WARN", "SHUTDOWN", err_msg)
        else:
            log_op(
                logger,
                "SHUTDOWN",
                "Экземпляр MeshCore отсутствует (mc=None), остановка объекта пропущена",
                "DEBUG",
            )

        await storage.write_diag("INFO", "SHUTDOWN", "Завершение работы выполнено")
        log_op(
            logger,
            "SHUTDOWN",
            "Завершение работы выполнено",
            "INFO",
            (time.monotonic() - t_stop) * 1000,
        )