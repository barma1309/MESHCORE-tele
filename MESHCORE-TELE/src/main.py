"""CLI entrypoint for the MeshCore telemetry collector."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from collector import run_collector
from config import Settings
from logger import create_logger, log_op

__version__ = "0.9.4"


def build_arg_parser(defaults: Settings) -> argparse.ArgumentParser:
    """Create and configure the command-line argument parser."""
    parser = argparse.ArgumentParser(description="MeshCore telemetry collector")
    parser.add_argument(
        "--port",
        type=str,
        default=defaults.port,
        help=f"Serial port for the MeshCore node (default: {defaults.port})",
    )
    parser.add_argument(
        "--baudrate",
        type=int,
        default=defaults.baudrate,
        help=f"Serial port baudrate (default: {defaults.baudrate})",
    )
    parser.add_argument(
        "--db-path",
        type=str,
        default=defaults.db_path,
        help=f"Path to the SQLite database file (default: {defaults.db_path})",
    )
    parser.add_argument(
        "--log-file",
        type=str,
        default="meshcore_debug.log",
        help="Path to the debug log file (default: meshcore_debug.log)",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Lower console log level from DEBUG to INFO",
    )
    parser.add_argument(
        "--metrics-interval",
        type=float,
        default=defaults.metrics_interval_sec,
        help=f"Background metrics polling interval in seconds (default: {defaults.metrics_interval_sec})",
    )
    parser.add_argument(
        "--reconnect-delay",
        type=float,
        default=defaults.reconnect_delay_sec,
        help=f"Delay between reconnect attempts in seconds (default: {defaults.reconnect_delay_sec})",
    )
    parser.add_argument(
        "--no-config-window",
        action="store_true",
        help="Skip the interactive startup prompt (also MESHCORE_CONFIG_WINDOW=0)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse CLI options, initialize logging, and run the async collector."""
    defaults = Settings.from_env()
    parser = build_arg_parser(defaults)
    args = parser.parse_args(argv)

    log_path = Path(args.log_file)
    if not log_path.is_absolute():
        log_path = Path(__file__).resolve().parent / log_path

    console_lvl = logging.INFO if args.quiet else logging.DEBUG

    logger = create_logger(
        name="meshcore_tele",
        log_file=log_path,
        level=logging.DEBUG,
        console_level=console_lvl,
    )

    settings = Settings(
        port=args.port,
        baudrate=args.baudrate,
        db_path=args.db_path,
        metrics_interval_sec=args.metrics_interval,
        reconnect_delay_sec=args.reconnect_delay,
        config_window_enabled=defaults.config_window_enabled and not args.no_config_window,
        config_window_timeout_sec=defaults.config_window_timeout_sec,
    )

    log_op(
        logger,
        "MAIN",
        (
            f"Starting CLI v{__version__}, console_level={logging.getLevelName(console_lvl)}, "
            f"log_file={log_path}"
        ),
        "INFO",
        version=__version__,
        log_file=str(log_path),
    )

    try:
        asyncio.run(
            run_collector(
                settings=settings,
                no_config_window=args.no_config_window,
                logger=logger,
            )
        )
    except KeyboardInterrupt:
        log_op(logger, "MAIN", "Stopped by user (KeyboardInterrupt)", "INFO")
        return 0
    except Exception as exc:
        logger.exception("Unhandled fatal error in main: %s", exc)
        return 1

    log_op(logger, "MAIN", "Collector exited cleanly", "INFO")
    return 0


if __name__ == "__main__":
    sys.exit(main())