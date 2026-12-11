"""Поиск типовых портов, проверка путей и прав доступа, диагностика команд и сводка устройства."""

import glob
import json
import logging
import os
import sys
import time
from typing import Any

import serial
from serial.tools import list_ports

_IS_WINDOWS = sys.platform == "win32"

if not _IS_WINDOWS:
    try:
        import grp
        import pwd
    except ImportError:
        grp = None
        pwd = None
else:
    grp = None
    pwd = None

from config import (
    COMMON_ACM_PORTS,
    EXTRA_CANDIDATE_PATTERNS,
    LEGACY_TTYS_PATTERNS,
)
from logger import log_op

__version__ = "0.6.2"
__module_name__ = "serial_diag"


def _format_owner(uid: int | None, gid: int | None) -> str:
    if _IS_WINDOWS or uid is None or gid is None:
        user_name = os.environ.get("USERNAME") or os.environ.get("USER") or "windows-user"
        return f"{user_name}:win32"

    if pwd is not None:
        try:
            user_name = pwd.getpwuid(uid).pw_name
        except KeyError:
            user_name = str(uid)
    else:
        user_name = str(uid)

    if grp is not None:
        try:
            group_name = grp.getgrgid(gid).gr_name
        except KeyError:
            group_name = str(gid)
    else:
        group_name = str(gid)

    return f"{user_name}({uid}):{group_name}({gid})"


def _norm_port(p: str) -> str:
    if _IS_WINDOWS and p.upper().startswith("COM"):
        return p.upper()
    return os.path.realpath(p)


def get_port_description(port: str) -> str:
    """Возвращает системное описание COM/TTY-порта (включая VID:PID на Windows, если есть)."""
    target = port.upper() if _IS_WINDOWS else port
    for info in list_ports.comports():
        dev = (info.device or "").upper() if _IS_WINDOWS else (info.device or "")
        if dev == target:
            vid_pid = (
                f" [VID:PID {info.vid:04X}:{info.pid:04X}]"
                if info.vid is not None and info.pid is not None
                else ""
            )
            return f"{info.description or 'unknown'}{vid_pid}"
    return "не найдено в списке портов"


def check_path_permissions(
    logger: logging.Logger,
    target_path: str,
    label: str = "PATH",
    need_read: bool = True,
    need_write: bool = True,
    need_exec: bool = False,
    check_parent_write: bool = True,
) -> bool:
    """
    Проверяет путь и права доступа к файлу/устройству и его родительскому каталогу.
    На Windows проверяет доступность пути/каталога без POSIX uid/gid/grp.
    Для узлов устройств в /dev (check_parent_write=False) не требует права записи в сам /dev.
    """
    t0 = time.monotonic()

    if _IS_WINDOWS and target_path.upper().startswith("COM"):
        exists_com = any(p.device.upper() == target_path.upper() for p in list_ports.comports())
        log_op(
            logger,
            f"PERM:{label}",
            f"Windows COM-порт {target_path!r}: detected={exists_com}",
            "DEBUG",
            (time.monotonic() - t0) * 1000,
        )
        return exists_com

    abs_path = os.path.abspath(target_path)
    parent_dir = os.path.dirname(abs_path) or "."

    if _IS_WINDOWS:
        log_op(
            logger,
            f"PERM:{label}",
            f"Проверяю путь={target_path!r} (abs={abs_path!r}) от {_format_owner(None, None)}",
            "DEBUG",
        )
        if not os.path.exists(parent_dir):
            log_op(logger, f"PERM:{label}", f"Родительский каталог {parent_dir} не существует", "WARN")
            return False

        if not os.path.lexists(abs_path):
            can_create = (
                os.access(parent_dir, os.W_OK) if (need_write and check_parent_write) else False
            )
            log_op(
                logger,
                f"PERM:{label}",
                f"Объект {abs_path} ещё не создан; каталог {parent_dir} доступен={can_create}",
                "DEBUG",
                (time.monotonic() - t0) * 1000,
            )
            return can_create

        ok = True
        if need_read and not os.access(abs_path, os.R_OK):
            log_op(logger, f"PERM:{label}", f"Нет права на чтение (R_OK) для {abs_path}", "WARN")
            ok = False
        if need_write and not os.access(abs_path, os.W_OK):
            log_op(logger, f"PERM:{label}", f"Нет права на запись (W_OK) для {abs_path}", "WARN")
            ok = False

        log_op(
            logger,
            f"PERM:{label}",
            f"Итог проверки прав для {abs_path}: ok={ok}",
            "DEBUG" if ok else "WARN",
            (time.monotonic() - t0) * 1000,
        )
        return ok

    euid = os.geteuid()
    egid = os.getegid()

    try:
        supp_gids = set(os.getgroups())
    except OSError:
        supp_gids = set()
    supp_gids.add(egid)

    log_op(
        logger,
        f"PERM:{label}",
        f"Проверяю путь={target_path!r} (abs={abs_path!r}) от {_format_owner(euid, egid)}",
        "DEBUG",
    )

    if not os.path.exists(parent_dir):
        log_op(logger, f"PERM:{label}", f"Родительский каталог {parent_dir} не существует", "WARN")
        return False

    try:
        p_stat = os.stat(parent_dir)
        log_op(
            logger,
            f"PERM:{label}",
            f"Каталог {parent_dir}: mode={oct(p_stat.st_mode)} owner={_format_owner(p_stat.st_uid, p_stat.st_gid)}",
            "TRACE",
        )
    except OSError as exc:
        log_op(logger, f"PERM:{label}", f"Не удалось прочитать stat каталога {parent_dir}: {exc}", "WARN")
        return False

    parent_mask = os.X_OK | (os.W_OK if (need_write and check_parent_write) else 0)
    if not os.access(parent_dir, parent_mask):
        log_op(
            logger,
            f"PERM:{label}",
            f"Нет прав доступа к каталогу {parent_dir} (check_parent_write={check_parent_write})",
            "WARN",
        )
        return False

    if not os.path.lexists(abs_path):
        log_op(
            logger,
            f"PERM:{label}",
            f"Объект {abs_path} ещё не создан; доступность каталога {parent_dir} проверена",
            "DEBUG",
            (time.monotonic() - t0) * 1000,
        )
        return (
            os.access(parent_dir, os.W_OK | os.X_OK)
            if (need_write and check_parent_write)
            else False
        )

    resolved_path = abs_path
    if os.path.islink(abs_path):
        try:
            link_target = os.readlink(abs_path)
        except OSError as exc:
            log_op(logger, f"PERM:{label}", f"Ошибка чтения симлинка {abs_path}: {exc}", "WARN")
            return False

        resolved_path = os.path.realpath(abs_path)
        log_op(
            logger,
            f"PERM:{label}",
            f"Симлинк {abs_path} -> {link_target} (realpath={resolved_path})",
            "DEBUG",
        )
        if not os.path.exists(resolved_path):
            log_op(
                logger,
                f"PERM:{label}",
                f"Битый симлинк {abs_path}: цель {resolved_path} не существует",
                "WARN",
            )
            return False

    try:
        st = os.stat(resolved_path)
    except OSError as exc:
        log_op(logger, f"PERM:{label}", f"Ошибка stat для {resolved_path}: {exc}", "WARN")
        return False

    in_group = st.st_gid in supp_gids
    log_op(
        logger,
        f"PERM:{label}",
        f"Объект {resolved_path}: mode={oct(st.st_mode)} owner={_format_owner(st.st_uid, st.st_gid)} in_group={in_group}",
        "DEBUG",
    )

    if euid != 0 and st.st_uid != 0 and st.st_uid != euid:
        log_op(
            logger,
            f"PERM:{label}",
            f"Владелец {resolved_path} ({_format_owner(st.st_uid, st.st_gid)}) отличается от текущего пользователя",
            "DEBUG",
        )

    ok = True
    if need_read and not os.access(resolved_path, os.R_OK):
        log_op(logger, f"PERM:{label}", f"Нет права на чтение (R_OK) для {resolved_path}", "WARN")
        ok = False
    if need_write and not os.access(resolved_path, os.W_OK):
        log_op(logger, f"PERM:{label}", f"Нет права на запись (W_OK) для {resolved_path}", "WARN")
        ok = False
    if need_exec and not os.access(resolved_path, os.X_OK):
        log_op(logger, f"PERM:{label}", f"Нет права на выполнение (X_OK) для {resolved_path}", "WARN")
        ok = False

    if not ok and euid != 0 and not in_group and grp is not None:
        try:
            dev_grp = grp.getgrgid(st.st_gid).gr_name
            log_op(
                logger,
                f"PERM:{label}",
                f"Подсказка: текущий пользователь не в группе '{dev_grp}' (gid={st.st_gid})",
                "WARN",
            )
        except KeyError:
            pass

    log_op(
        logger,
        f"PERM:{label}",
        f"Итог проверки прав для {resolved_path}: ok={ok}",
        "DEBUG" if ok else "WARN",
        (time.monotonic() - t0) * 1000,
    )
    return ok


def check_runtime_paths(
    logger: logging.Logger,
    db_path: str,
    debug_log_path: str,
) -> bool:
    """Проверяет пути и права для базы SQLite и дебаг-журнала."""
    log_op(logger, "PATHS", "Проверяю пути и права для БД и дебаг-лога", "INFO")
    db_ok = check_path_permissions(logger, db_path, label="DB", need_read=True, need_write=True)
    log_ok = check_path_permissions(
        logger, debug_log_path, label="LOG", need_read=True, need_write=True
    )
    if not db_ok or not log_ok:
        log_op(
            logger,
            "PATHS",
            f"Проблема с путями/правами хранилища: db_ok={db_ok}, log_ok={log_ok}",
            "ERROR",
        )
        return False
    return True


def discover_serial_ports(
    logger: logging.Logger,
    include_extra: bool = True,
    include_legacy_ttys: bool = False,
) -> list[str]:
    """Собирает уникальные порты: COM* на Windows или /dev/ttyACM* на POSIX."""
    t0 = time.monotonic()
    found: list[str] = []

    if _IS_WINDOWS:
        for port_info in list_ports.comports():
            dev = port_info.device
            if dev and dev not in found:
                found.append(dev)
                log_op(
                    logger,
                    "DISCOVER",
                    f"[WIN_COM] Добавлен кандидат: {dev} ({port_info.description})",
                    "DEBUG",
                )
        log_op(
            logger,
            "DISCOVER",
            f"Найдено уникальных портов: {len(found)} -> {found}",
            "INFO",
            (time.monotonic() - t0) * 1000,
        )
        return found

    seen_real: set[str] = set()

    def _add(path: str, source: str) -> None:
        if not os.path.lexists(path):
            log_op(logger, "DISCOVER", f"[{source}] Путь {path} отсутствует", "TRACE")
            return
        if os.path.islink(path) and not os.path.exists(path):
            log_op(logger, "DISCOVER", f"[{source}] Битый симлинк {path}", "WARN")
            return
        real = os.path.realpath(path)
        if real in seen_real:
            log_op(logger, "DISCOVER", f"[{source}] Пропускаю дубль {path} -> {real}", "TRACE")
            return
        seen_real.add(real)
        found.append(path)
        log_op(logger, "DISCOVER", f"[{source}] Добавлен кандидат: {path} (real={real})", "DEBUG")

    for path in COMMON_ACM_PORTS:
        _add(path, "ACM_COMMON")

    if include_extra:
        for pattern in EXTRA_CANDIDATE_PATTERNS:
            for path in sorted(glob.glob(pattern)):
                _add(path, f"EXTRA:{pattern}")

    if include_legacy_ttys:
        for pattern in LEGACY_TTYS_PATTERNS:
            for path in sorted(glob.glob(pattern)):
                _add(path, f"LEGACY:{pattern}")

    log_op(
        logger,
        "DISCOVER",
        f"Найдено уникальных портов: {len(found)} -> {found}",
        "INFO",
        (time.monotonic() - t0) * 1000,
    )
    return found


def probe_single_port(
    logger: logging.Logger,
    port: str,
    baudrate: int,
    commands: list[str],
) -> tuple[bool, bool]:
    """Проверяет путь и права порта, открывает его и отправляет проверочные команды."""
    t_port = time.monotonic()
    log_op(logger, "PROBE", f"Проверка порта {port} @ {baudrate} baud", "INFO")

    if not check_path_permissions(
        logger,
        port,
        label="PORT",
        need_read=True,
        need_write=True,
        check_parent_write=False,
    ):
        log_op(logger, "PROBE:PERMS", f"Проверка пути/прав для {port} не пройдена", "WARN")
        return False, False

    real_path = port if (_IS_WINDOWS and port.upper().startswith("COM")) else os.path.realpath(port)
    got_reply = False
    t_open = time.monotonic()
    log_op(logger, "PROBE:OPEN", f"Открываю {real_path} через serial.Serial", "DEBUG")
    try:
        with serial.Serial(
            port=real_path,
            baudrate=baudrate,
            timeout=0.3,
            write_timeout=1.0,
            dsrdtr=False,
            rtscts=False,
        ) as ser:
            log_op(
                logger,
                "PROBE:OPEN",
                f"Порт {real_path} открыт; is_open={ser.is_open}",
                "INFO",
                (time.monotonic() - t_open) * 1000,
            )

            t_wait = time.monotonic()
            time.sleep(0.25)
            initial_raw = ser.read(1024)
            if initial_raw:
                got_reply = True
                log_op(
                    logger,
                    "PROBE:RX_INIT",
                    f"Стартовые данные ({len(initial_raw)} B): {initial_raw!r} | hex={initial_raw.hex()}",
                    "INFO",
                    (time.monotonic() - t_wait) * 1000,
                )
            else:
                log_op(
                    logger,
                    "PROBE:RX_INIT",
                    "Стартовых данных на открытии порта нет",
                    "DEBUG",
                    (time.monotonic() - t_wait) * 1000,
                )

            for idx, cmd in enumerate(commands, start=1):
                t_cmd = time.monotonic()
                payload = (cmd + "\r\n").encode("utf-8")
                log_op(
                    logger,
                    "PROBE:CMD",
                    f"[{idx}/{len(commands)}] Отправляю {cmd!r} ({payload!r})",
                    "DEBUG",
                )
                ser.reset_input_buffer()
                written = ser.write(payload)
                ser.flush()
                log_op(
                    logger,
                    "PROBE:CMD",
                    f"[{idx}/{len(commands)}] Записано {written} B, жду отклик 350 мс...",
                    "TRACE",
                )
                time.sleep(0.35)

                resp = ser.read(1024)
                dt_cmd = (time.monotonic() - t_cmd) * 1000
                if resp:
                    got_reply = True
                    text = resp.decode("utf-8", errors="replace").strip()
                    log_op(
                        logger,
                        "PROBE:CMD",
                        f"[{idx}/{len(commands)}] ОТКЛИК на {cmd!r} ({len(resp)} B): "
                        f"text={text!r} | hex={resp.hex()}",
                        "INFO",
                        dt_cmd,
                    )
                else:
                    log_op(
                        logger,
                        "PROBE:CMD",
                        f"[{idx}/{len(commands)}] Нет отклика на {cmd!r}",
                        "DEBUG",
                        dt_cmd,
                    )

            ser.reset_input_buffer()
            ser.reset_output_buffer()

        log_op(
            logger,
            "PROBE:DONE",
            f"Порт {real_path} закрыт (got_reply={got_reply})",
            "INFO",
            (time.monotonic() - t_port) * 1000,
        )
        return True, got_reply

    except serial.SerialException as exc:
        log_op(
            logger,
            "PROBE:ERROR",
            f"Ошибка при работе с {real_path}: {exc}",
            "WARN",
            (time.monotonic() - t_port) * 1000,
        )
        return False, False


def select_port_and_diagnose(
    logger: logging.Logger,
    configured_port: str | None,
    baudrate: int,
    commands: list[str],
    allow_fallback: bool = True,
    include_extra: bool = True,
    include_legacy_ttys: bool = False,
) -> str | None:
    """Выбирает порт с откликом или первый доступный открытый порт."""
    t0 = time.monotonic()
    candidates: list[str] = []

    if configured_port and configured_port.lower() != "auto":
        log_op(
            logger,
            "SELECT",
            f"Задан порт {configured_port} (fallback={allow_fallback})",
            "INFO",
        )
        candidates.append(configured_port)
        if allow_fallback:
            for p in discover_serial_ports(
                logger,
                include_extra=include_extra,
                include_legacy_ttys=include_legacy_ttys,
            ):
                if _norm_port(p) != _norm_port(configured_port) and p not in candidates:
                    candidates.append(p)
    else:
        log_op(logger, "SELECT", "Автопоиск портов", "INFO")
        candidates = discover_serial_ports(
            logger,
            include_extra=include_extra,
            include_legacy_ttys=include_legacy_ttys,
        )

    if not candidates:
        log_op(logger, "SELECT", "Кандидаты портов не найдены", "ERROR")
        return None

    log_op(logger, "SELECT", f"Кандидаты ({len(candidates)}): {candidates}", "DEBUG")

    opened_fallback: str | None = None
    for idx, port in enumerate(candidates):
        is_primary = (
            configured_port is not None
            and configured_port.lower() != "auto"
            and idx == 0
        )
        log_op(logger, "SELECT", f"Шаг [{idx + 1}/{len(candidates)}]: {port}", "DEBUG")
        opened, replied = probe_single_port(logger, port, baudrate, commands)

        if opened and replied:
            log_op(
                logger,
                "SELECT",
                f"Выбран порт с откликом: {port}",
                "INFO",
                (time.monotonic() - t0) * 1000,
            )
            return port

        if opened and opened_fallback is None:
            opened_fallback = port
            log_op(logger, "SELECT", f"Резервный открытый порт: {opened_fallback}", "DEBUG")

        if is_primary and not allow_fallback:
            log_op(logger, "SELECT", f"Фолбэк отключён, останов на {port}", "WARN")
            return port if opened else None

    if opened_fallback:
        log_op(
            logger,
            "SELECT",
            f"Отклик не получен, использую открытый порт: {opened_fallback}",
            "WARN",
            (time.monotonic() - t0) * 1000,
        )
        return opened_fallback

    log_op(logger, "SELECT", "Ни один порт открыть не удалось", "ERROR", (time.monotonic() - t0) * 1000)
    return None


def _format_mode(self_info: dict[str, Any], device_info: dict[str, Any]) -> str:
    """Формирует понятное описание режима работы узла по данным прошивки."""
    parts = ["USB Serial Companion (binary MeshCore)"]
    adv_type = self_info.get("adv_type")
    if adv_type is not None:
        parts.append(f"adv_type={adv_type}")
    role = device_info.get("role") or device_info.get("mode")
    if role:
        parts.append(f"role={role}")
    return " | ".join(parts)


async def print_and_log_device_summary(
    mc: Any,
    port: str,
    baudrate: int,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Собирает и выводит информацию об устройстве, режиме, прошивке и настройках."""
    info = dict(getattr(mc, "self_info", None) or {})
    device_payload: dict[str, Any] = {}

    commands = getattr(mc, "commands", None)
    if commands is not None and hasattr(commands, "send_device_query"):
        try:
            ev = await commands.send_device_query()
            if ev is not None and isinstance(getattr(ev, "payload", None), dict):
                device_payload = dict(ev.payload)
        except Exception as exc:
            device_payload = {"device_query_error": str(exc)}

    stats_core: dict[str, Any] = {}
    if commands is not None and hasattr(commands, "get_stats_core"):
        try:
            ev_stats = await commands.get_stats_core()
            if ev_stats is not None and isinstance(getattr(ev_stats, "payload", None), dict):
                stats_core = dict(ev_stats.payload)
        except Exception:
            pass

    port_desc = get_port_description(port)
    mode_str = _format_mode(info, device_payload)

    firmware_ver = (
        device_payload.get("fw_ver")
        or device_payload.get("firmware_version")
        or device_payload.get("version")
        or device_payload.get("ver")
        or info.get("fw_ver")
        or "не передаётся в SELF_INFO / device_query"
    )
    board_or_hw = (
        device_payload.get("model")
        or device_payload.get("board")
        or device_payload.get("hw_model")
        or f"Порт: {port_desc}"
    )

    summary = {
        "port": port,
        "baudrate": baudrate,
        "port_description": port_desc,
        "mode": mode_str,
        "name": info.get("name"),
        "public_key": info.get("public_key"),
        "board_or_port_hw": board_or_hw,
        "firmware_version": firmware_ver,
        "radio": {
            "freq_mhz": info.get("radio_freq"),
            "bw_khz": info.get("radio_bw"),
            "sf": info.get("radio_sf"),
            "cr": info.get("radio_cr"),
            "tx_power_dbm": info.get("tx_power"),
            "max_tx_power_dbm": info.get("max_tx_power"),
        },
        "telemetry_modes": {
            "base": info.get("telemetry_mode_base"),
            "loc": info.get("telemetry_mode_loc"),
            "env": info.get("telemetry_mode_env"),
        },
        "contacts": {
            "manual_add_contacts": info.get("manual_add_contacts"),
            "multi_acks": info.get("multi_acks"),
            "adv_loc_policy": info.get("adv_loc_policy"),
            "adv_coords": [info.get("adv_lat"), info.get("adv_lon")],
            "cached_contacts_count": len(getattr(mc, "contacts", None) or {}),
        },
        "device_query_raw": device_payload or None,
        "stats_core": stats_core or None,
    }

    lines = [
        "=== СВОДКА УСТРОЙСТВА MESHCORE ===",
        f"Порт / скорость : {port} @ {baudrate} ({port_desc})",
        f"Режим работы   : {mode_str}",
        f"Имя узла       : {info.get('name')} | Ключ: {str(info.get('public_key') or '')[:16]}...",
        f"Плата / порт   : {board_or_hw}",
        f"Версия прошивк.: {firmware_ver}",
        (
            "Радио          : "
            f"{info.get('radio_freq')} MHz | BW {info.get('radio_bw')} kHz | "
            f"SF{info.get('radio_sf')} | CR{info.get('radio_cr')} | "
            f"TX {info.get('tx_power')}/{info.get('max_tx_power')} dBm"
        ),
        (
            "Телеметрия     : "
            f"base={info.get('telemetry_mode_base')}, "
            f"loc={info.get('telemetry_mode_loc')}, "
            f"env={info.get('telemetry_mode_env')}"
        ),
        (
            "Контакты / adv : "
            f"manual_add={info.get('manual_add_contacts')}, "
            f"multi_acks={info.get('multi_acks')}, "
            f"loc_policy={info.get('adv_loc_policy')}, "
            f"coords=({info.get('adv_lat')}, {info.get('adv_lon')}), "
            f"в кэше={len(getattr(mc, 'contacts', None) or {})}"
        ),
    ]
    if device_payload:
        lines.append(f"Device query   : {json.dumps(device_payload, ensure_ascii=False, default=str)}")
    lines.append("==================================")

    text_block = "\n".join(lines)
    print(text_block)
    if logger is not None:
        logger.info("\n%s", text_block)

    return summary