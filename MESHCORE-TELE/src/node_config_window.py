"""Non-blocking startup interactive prompt with TTY checks and timeout handling."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from typing import Any

from logger import log_op

__version__ = "0.9.4"


def _parse_bool_env(name: str, default: bool = True) -> bool:
    """Parse a boolean flag from the environment."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def is_config_window_enabled(
    no_config_window_flag: bool = False,
    enabled_from_settings: bool = True,
) -> bool:
    """Return True if the startup prompt is allowed by CLI flag, settings, and env."""
    if no_config_window_flag or not enabled_from_settings:
        return False
    return _parse_bool_env("MESHCORE_CONFIG_WINDOW", default=True)


def _has_interactive_stdin() -> bool:
    """Return True only when standard input is open and attached to a TTY."""
    if sys.stdin is None or sys.stdin.closed:
        return False
    try:
        return bool(sys.stdin.isatty())
    except Exception:
        return False


def _prompt_line_nonblocking(prompt: str, timeout_sec: float) -> str | None:
    """
    Display `prompt` and wait up to `timeout_sec` for a line without leaving a blocked
    reader thread behind after timeout. Uses `msvcrt` on Windows and `select` on POSIX.
    """
    sys.stdout.write(prompt)
    sys.stdout.flush()

    end_ts = time.monotonic() + max(0.0, timeout_sec)

    if os.name == "nt":
        import msvcrt

        buf: list[str] = []
        while time.monotonic() < end_ts:
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\r", "\n"):
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                    return "".join(buf).strip()
                if ch == "\x08":
                    if buf:
                        buf.pop()
                        sys.stdout.write("\b \b")
                        sys.stdout.flush()
                elif ch == "\x03":
                    raise KeyboardInterrupt
                else:
                    buf.append(ch)
                    sys.stdout.write(ch)
                    sys.stdout.flush()
            time.sleep(0.05)
        sys.stdout.write("\n")
        sys.stdout.flush()
        return None

    import select

    while True:
        remaining = end_ts - time.monotonic()
        if remaining <= 0:
            sys.stdout.write("\n")
            sys.stdout.flush()
            return None
        readable, _, _ = select.select([sys.stdin], [], [], min(remaining, 0.1))
        if readable:
            line = sys.stdin.readline()
            if not line:
                return None
            return line.rstrip("\r\n").strip()


async def run_config_window(
    mc: Any = None,
    logger: Any = None,
    timeout_sec: int = 30,
    no_config_window_flag: bool = False,
    enabled_from_settings: bool = True,
) -> dict[str, Any]:
    """
    Run a short interactive prompt after connecting:
    - Enter / 's' / 'skip': continue normal collection
    - 'm' / 'metrics': trigger an immediate stats query if available
    - 'i' / 'info': trigger a device info query if available
    """
    t0 = time.perf_counter()
    result: dict[str, Any] = {"answered": False, "choice": None, "action_taken": None}

    if not is_config_window_enabled(
        no_config_window_flag=no_config_window_flag,
        enabled_from_settings=enabled_from_settings,
    ):
        log_op(
            logger,
            "CONFIG_WINDOW",
            "Startup prompt disabled by flag or environment",
            "INFO",
            started_at=t0,
        )
        return result

    if not _has_interactive_stdin():
        log_op(
            logger,
            "CONFIG_WINDOW",
            "Interactive stdin (TTY) unavailable; skipping prompt",
            "INFO",
            started_at=t0,
        )
        return result

    log_op(
        logger,
        "CONFIG_WINDOW",
        f"Opened interactive startup prompt for {timeout_sec}s",
        "INFO",
        started_at=t0,
        timeout_sec=timeout_sec,
    )

    prompt = (
        f"\n[Startup Prompt ({timeout_sec}s)] Choose action "
        "([Enter]/s = continue, m = poll metrics now, i = device info): "
    )
    answer = await asyncio.to_thread(_prompt_line_nonblocking, prompt, float(timeout_sec))

    if answer is None:
        log_op(
            logger,
            "CONFIG_WINDOW",
            "Startup prompt timed out; continuing collector",
            "INFO",
            started_at=t0,
        )
        return result

    choice = answer.lower()
    result["answered"] = True
    result["choice"] = choice

    commands = getattr(mc, "commands", None) if mc is not None else None
    if choice in ("m", "metrics") and commands is not None:
        for method_name in ("get_stats_core", "get_stats_radio", "get_stats_packets"):
            fn = getattr(commands, method_name, None)
            if callable(fn):
                res = fn()
                if asyncio.iscoroutine(res):
                    await res
        result["action_taken"] = "requested_stats"
        log_op(
            logger,
            "CONFIG_WINDOW",
            "Triggered immediate stats poll from startup prompt",
            "INFO",
            started_at=t0,
            choice=choice,
        )
    elif choice in ("i", "info") and commands is not None:
        fn = getattr(commands, "send_device_query", None)
        if callable(fn):
            res = fn()
            if asyncio.iscoroutine(res):
                await res
        result["action_taken"] = "requested_device_info"
        log_op(
            logger,
            "CONFIG_WINDOW",
            "Triggered device info query from startup prompt",
            "INFO",
            started_at=t0,
            choice=choice,
        )
    else:
        result["action_taken"] = "continue"
        log_op(
            logger,
            "CONFIG_WINDOW",
            "User confirmed startup prompt; continuing",
            "INFO",
            started_at=t0,
            choice=choice or "<enter>",
        )

    return result