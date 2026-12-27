#!/usr/bin/env python3
"""Entry point CLI for launching the AI Tools Usage & Cost Visualizer."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
import webbrowser
from collections.abc import Callable
from http.client import HTTPConnection, HTTPException
from inspect import signature
from pathlib import Path
from time import monotonic

# Ensure project root is in Python sys.path
PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import uvicorn  # noqa: E402


def _browser_host(host: str) -> str:
    if host == "0.0.0.0":
        return "127.0.0.1"
    if host == "::":
        return "::1"
    return host


def _dashboard_url(host: str, port: int) -> str:
    authority = f"[{host}]" if ":" in host else host
    return f"http://{authority}:{port}"


def print_banner(host: str, port: int, reload: bool, auto_open: bool, display_host: str | None = None) -> None:
    """Print an attractive, informative startup banner to the console."""
    url = _dashboard_url(display_host or _browser_host(host), port)
    cyan = "\033[96m"
    green = "\033[92m"
    yellow = "\033[93m"
    magenta = "\033[95m"
    bold = "\033[1m"
    dim = "\033[2m"
    reset = "\033[0m"

    banner = f"""
{cyan}{bold}╔═══════════════════════════════════════════════════════════════════╗
║                 AI Tools Usage & Cost Visualizer                  ║
║               Real-Time Codex & AGY Telemetry Server              ║
╚═══════════════════════════════════════════════════════════════════╝{reset}
  {green}●{reset} {bold}Dashboard UI:{reset}    {magenta}{bold}{url}{reset}
  {dim}├─ Host:{reset}          {host}
  {dim}├─ Port:{reset}          {port}
  {dim}├─ Hot Reload:{reset}    {green if reload else yellow}{'Enabled (uvicorn watcher)' if reload else 'Disabled'}{reset}
  {dim}└─ Auto-browser:{reset}  {'Enabled' if auto_open else 'Disabled'}

  {dim}Press Ctrl+C to stop the server.{reset}
"""
    print(banner)


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="Launch the AI Tools Usage & Cost Visualizer dashboard server."
    )
    parser.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Host IP interface to bind server to (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Port number to listen on (default: 8765)",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="Automatically open dashboard in default web browser upon launch",
    )
    parser.add_argument(
        "--no-reload",
        action="store_true",
        help="Disable uvicorn auto-reload",
    )
    args = parser.parse_args()
    if not (1 <= args.port <= 65535):
        parser.error(f"Port must be between 1 and 65535 (received: {args.port})")
    return args


def _healthy(host: str, port: int, timeout: float) -> bool:
    connection = HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request("GET", "/api/health", headers={"Connection": "close"})
        with connection.getresponse() as response:
            return response.status == 200
    except (OSError, HTTPException):
        return False
    finally:
        connection.close()


def _open_when_ready(
    host: str, port: int, stop: threading.Event, *,
    listening: Callable[[], bool] | None = None, timeout: float = 60.0,
) -> None:
    deadline = monotonic() + timeout
    delay = 0.02
    while not stop.is_set() and (remaining := deadline - monotonic()) > 0:
        if (listening is None or listening()) and _healthy(host, port, min(0.25, remaining)):
            if stop.is_set():
                return
            try:
                webbrowser.open(_dashboard_url(host, port))
            except Exception as exc:
                print(f"Warning: Failed to launch browser: {exc}")
            return
        stop.wait(min(delay, max(0, deadline - monotonic())))
        delay = min(delay * 2, 0.25)


def _start_browser_waiter(
    host: str, port: int, stop: threading.Event, *, listening: Callable[[], bool] | None = None,
) -> None:
    threading.Thread(
        target=_open_when_ready, args=(host, port, stop), kwargs={"listening": listening}, daemon=True,
    ).start()


def _serve_with_browser(host: str, port: int, *, reload_enabled: bool, display_host: str) -> None:
    config = uvicorn.Config("src.app:app", host=host, port=port, reload=reload_enabled)
    server = uvicorn.Server(config)
    stop = threading.Event()
    try:
        if config.should_reload or config.workers > 1:
            from uvicorn.supervisors import ChangeReload, Multiprocess

            supervisor = ChangeReload if config.should_reload else Multiprocess
            # Newer Uvicorn worker supervisors construct their own server.
            options = {"target": server.run} if "target" in signature(supervisor).parameters else {}
            # Reserve the port before polling. The supervisor passes it to its server process.
            with config.bind_socket() as listener:
                _start_browser_waiter(display_host, port, stop)
                supervisor(config, sockets=[listener], **options).run()
        else:
            # Wait for Uvicorn to bind the port so a conflicting process cannot pass health.
            _start_browser_waiter(display_host, port, stop, listening=lambda: server.started)
            server.run()
            if not server.started:
                raise SystemExit(3)  # Uvicorn's startup failure exit status.
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()


def _start_month_read() -> None:
    try:
        from src.parsers.landing import prewarm

        prewarm()
    except Exception:
        logging.getLogger(__name__).debug("Early month read unavailable", exc_info=True)


def main() -> None:
    """Run the server."""
    args = parse_args()
    reload_enabled = not args.no_reload
    display_host = _browser_host(args.host)
    if (not reload_enabled and os.environ.get("WEB_CONCURRENCY", "1") == "1"
            and os.environ.get("AI_USAGE_PREWARM", "1") != "0" and os.environ.get("AI_USAGE_STAGED", "1") != "0"):
        threading.Thread(target=_start_month_read, name="month-read", daemon=True).start()

    print_banner(
        host=args.host,
        port=args.port,
        reload=reload_enabled,
        auto_open=args.open,
        display_host=display_host,
    )

    if args.open:
        _serve_with_browser(args.host, args.port, reload_enabled=reload_enabled, display_host=display_host)
    else:
        uvicorn.run("src.app:app", host=args.host, port=args.port, reload=reload_enabled)


if __name__ == "__main__":
    main()
