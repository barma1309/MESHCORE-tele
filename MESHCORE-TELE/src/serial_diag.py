"""Поиск типовых портов, проверка путей и прав доступа, диагностика команд."""

import glob
import grp
import logging
import os
import pwd
import time
import serial

from config import (
    COMMON_ACM_PORTS,
    EXTRA_CANDIDATE_PATTERNS,
    LEGACY_TTYS_PATTERNS,
)
from logger import log_op

__version__ = "0.6.1"
__module_name__ = "serial_diag"


def _format_owner(uid: int, gid: int) -> str:
    try:
        user_name = pwd.getpwuid(uid).pw_name
    except KeyError:
        user_name = str(uid)
    try:
        group_name = grp.getgrgid(gid).gr_name
    except KeyError:
        group_name = str(gid)
    return f"{user_name}({uid}):{group_name}({gid})"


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
    Для узлов устройств в /dev (check_parent_write=False) не требует права записи в сам /dev.
    """
    t0 = time.monotonic()
    abs_path = os.path.abspath(target_path)
    parent_dir = os.path.dirname(abs_path) or "."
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
        return os.access(parent_dir, os.W_OK | os.X_OK) if (need_write and check_parent_write) else False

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

    if not ok and euid != 0 and not in_group:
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
    """Собирает уникальные порты, начиная с /dev/ttyACM0 и /dev/ttyACM1."""
    t0 = time.monotonic()
    found: list[str] = []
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

    real_path = os.path.realpath(port)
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
                if os.path.realpath(p) != os.path.realpath(configured_port) and p not in candidates:
                    candidates.append(p)
    else:
        log_op(logger, "SELECT", "Автопоиск (приоритет /dev/ttyACM0 и /dev/ttyACM1)", "INFO")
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
