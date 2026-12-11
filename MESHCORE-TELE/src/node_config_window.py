"""Интерактивный диалог настройки узла MeshCore после вывода сводки."""

import asyncio
import sys
from typing import Any

from logger import log_op
from storage import TelemetryStorage

__version__ = "0.2.1"
__module_name__ = "node_config_window"


def _read_line_sync(prompt: str) -> str:
    sys.stdout.write(prompt)
    sys.stdout.flush()
    return sys.stdin.readline()


async def _ask_enter_edit_mode(timeout_sec: float = 30.0) -> bool:
    """Спрашивает оператора в прямом диалоге; при Enter или таймауте возвращает False."""
    prompt = (
        f"\nИзменить настройки узла (имя, freq, bw, sf, cr)? "
        f"[y/N, Enter = пропустить, ожидание {int(timeout_sec)} сек]: "
    )
    try:
        line = await asyncio.wait_for(
            asyncio.to_thread(_read_line_sync, prompt),
            timeout=timeout_sec,
        )
    except asyncio.TimeoutError:
        print("\nВремя ожидания истекло (30 сек). Возврат в штатный режим.")
        return False
    except (EOFError, KeyboardInterrupt):
        print("\nВвод прерван. Возврат в штатный режим.")
        return False

    answer = line.strip().lower()
    return answer in ("y", "yes", "д", "да", "1", "true", "edit", "cfg")


def _prompt_str(label: str, current: Any, fallback: str = "") -> str:
    default_val = str(current) if current is not None else fallback
    raw = input(
        f"{label} [сейчас на устройстве: {default_val!r} | Enter = оставить]: "
    ).strip()
    return raw if raw else default_val


def _prompt_float(label: str, current: Any, fallback: float) -> float:
    default_val = float(current) if current is not None else float(fallback)
    while True:
        raw = (
            input(f"{label} [сейчас на устройстве: {default_val} | Enter = оставить]: ")
            .strip()
            .replace(",", ".")
        )
        if not raw:
            return default_val
        try:
            return float(raw)
        except ValueError:
            print("  Введите число (например, 433.65 или 125.0) или нажмите Enter.")


def _prompt_int(label: str, current: Any, fallback: int) -> int:
    default_val = int(current) if current is not None else int(fallback)
    while True:
        raw = (
            input(f"{label} [сейчас на устройстве: {default_val} | Enter = оставить]: ")
            .strip()
        )
        if not raw:
            return default_val
        try:
            return int(raw)
        except ValueError:
            print("  Введите целое число (например, 8) или нажмите Enter.")


def _prompt_yes_no(label: str, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    raw = input(f"{label} [{hint}]: ").strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes", "д", "да", "1", "true")


async def _try_reboot_node(mc: Any, storage: TelemetryStorage, logger: Any) -> bool:
    """Пробует перезагрузить узел через доступный метод mc.commands, если он есть."""
    commands = getattr(mc, "commands", None)
    if commands is None:
        log_op(logger, "NODE_CFG", "Объект mc.commands недоступен, перезагрузка пропущена", "WARN")
        return False

    reboot_method = None
    for attr_name in ("reboot", "send_reboot", "restart"):
        if hasattr(commands, attr_name) and callable(getattr(commands, attr_name)):
            reboot_method = getattr(commands, attr_name)
            log_op(logger, "NODE_CFG", f"Вызываю команду перезагрузки {attr_name}()...", "INFO")
            break

    if reboot_method is None:
        log_op(
            logger,
            "NODE_CFG",
            "В mc.commands нет метода reboot/send_reboot; перезагрузка пропущена",
            "WARN",
        )
        return False

    try:
        res = reboot_method()
        if asyncio.iscoroutine(res):
            ev = await res
            log_op(logger, "NODE_CFG", f"Результат перезагрузки: {ev}", "INFO")
        await storage.write_diag("INFO", "NODE_CFG", "Выполнена команда перезагрузки узла")
        return True
    except Exception as exc:
        err_msg = f"Ошибка при вызове перезагрузки узла: {type(exc).__name__}: {exc}"
        log_op(logger, "NODE_CFG", err_msg, "WARN")
        await storage.write_diag("WARN", "NODE_CFG", err_msg)
        return False


async def _close_stale_session(mc: Any, logger: Any) -> None:
    """Аккуратно закрывает старый сеанс MeshCore перед переподключением после reboot."""
    if mc is None:
        return
    if hasattr(mc, "stop_auto_message_fetching"):
        try:
            await mc.stop_auto_message_fetching()
        except Exception:
            pass
    if hasattr(mc, "disconnect"):
        try:
            await mc.disconnect()
            log_op(logger, "NODE_CFG", "Старый сеанс MeshCore закрыт перед переподключением", "DEBUG")
        except Exception as exc:
            log_op(
                logger,
                "NODE_CFG",
                f"Закрытие старого сеанса после reboot завершилось с предупреждением: {exc}",
                "DEBUG",
            )


async def maybe_configure_node_window(
    mc: Any,
    port: str,
    baudrate: int,
    storage: TelemetryStorage,
    logger: Any,
    window_sec: float = 30.0,
    post_reboot_wait_sec: float = 3.0,
) -> bool:
    """
    Открывает прямой диалог настройки на window_sec секунд.
    Возвращает True, если устройство было перезагружено и требуется переподключение.
    """
    log_op(
        logger,
        "NODE_CFG",
        f"Окно диалога настройки узла ({int(window_sec)} сек): ожидание ответа оператора",
        "INFO",
    )

    want_edit = await _ask_enter_edit_mode(window_sec)
    if not want_edit:
        info_msg = "Настройка пропущена. Возврат в штатный режим."
        print(info_msg)
        log_op(logger, "NODE_CFG", info_msg, "INFO")
        return False

    log_op(logger, "NODE_CFG", "Оператор выбрал изменение настроек узла", "INFO")
    await storage.write_diag("INFO", "NODE_CFG", "Оператор вошёл в режим настройки узла")

    info = dict(getattr(mc, "self_info", None) or {})
    cur_name = info.get("name", "")
    cur_freq = info.get("radio_freq", 433.65)
    cur_bw = info.get("radio_bw", 125.0)
    cur_sf = info.get("radio_sf", 8)
    cur_cr = info.get("radio_cr", 8)

    print("\n--- Ввод новых параметров узла ---")
    try:
        new_name = await asyncio.to_thread(_prompt_str, "Имя узла (name)", cur_name, "")
        new_freq = await asyncio.to_thread(_prompt_float, "Частота MHz (freq)", cur_freq, 433.65)
        new_bw = await asyncio.to_thread(_prompt_float, "Полоса kHz (bw)", cur_bw, 125.0)
        new_sf = await asyncio.to_thread(_prompt_int, "Spreading Factor (sf)", cur_sf, 8)
        new_cr = await asyncio.to_thread(_prompt_int, "Coding Rate (cr)", cur_cr, 8)
        do_reboot = await asyncio.to_thread(
            _prompt_yes_no, "Перезагрузить устройство после применения настроек?", True
        )
    except (KeyboardInterrupt, EOFError):
        warn_msg = "Ввод параметров прерван оператором. Возврат в штатный режим."
        print(f"\n{warn_msg}")
        log_op(logger, "NODE_CFG", warn_msg, "WARN")
        return False

    commands = getattr(mc, "commands", None)
    if commands is None:
        err_msg = "Не найден mc.commands для отправки настроек"
        print(err_msg)
        log_op(logger, "NODE_CFG", err_msg, "ERROR")
        return False

    rebooted = False
    try:
        if str(new_name) != str(cur_name):
            res_name = await commands.set_name(str(new_name))
            log_op(logger, "NODE_CFG", f"set_name({new_name!r}) -> {res_name}", "INFO")
            await storage.write_diag("INFO", "NODE_CFG", f"Изменено имя узла на {new_name!r}")
        else:
            log_op(logger, "NODE_CFG", "Имя узла не изменено", "DEBUG")

        radio_changed = (
            float(new_freq) != float(cur_freq)
            or float(new_bw) != float(cur_bw)
            or int(new_sf) != int(cur_sf)
            or int(new_cr) != int(cur_cr)
        )
        if radio_changed:
            res_radio = await commands.set_radio(
                float(new_freq),
                float(new_bw),
                int(new_sf),
                int(new_cr),
            )
            log_op(
                logger,
                "NODE_CFG",
                f"set_radio({new_freq}, {new_bw}, {new_sf}, {new_cr}) -> {res_radio}",
                "INFO",
            )
            await storage.write_diag(
                "INFO",
                "NODE_CFG",
                f"Применены параметры радио: freq={new_freq}, bw={new_bw}, sf={new_sf}, cr={new_cr}",
            )
        else:
            log_op(logger, "NODE_CFG", "Радиопараметры не изменены", "DEBUG")

        if do_reboot:
            rebooted = await _try_reboot_node(mc, storage, logger)
            await _close_stale_session(mc, logger)
            if rebooted and post_reboot_wait_sec > 0:
                log_op(
                    logger,
                    "NODE_CFG",
                    f"Ожидаю {post_reboot_wait_sec:.1f} сек перезапуска USB-CDC узла на {port}...",
                    "INFO",
                )
                await asyncio.sleep(post_reboot_wait_sec)

        print("Настройка завершена. Возврат в штатный режим работы...\n")
        log_op(logger, "NODE_CFG", "Настройка завершена, возврат в штатный режим", "INFO")

    except Exception as exc:
        err_msg = f"Ошибка при применении настроек узла: {type(exc).__name__}: {exc}"
        print(err_msg)
        log_op(logger, "NODE_CFG", err_msg, "ERROR")
        await storage.write_diag("ERROR", "NODE_CFG", err_msg)

    return rebooted