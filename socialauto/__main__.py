"""python -m socialauto serve | mcp | status"""
from __future__ import annotations

import argparse
import json
import logging
import socket
import sys
import threading
import time
import webbrowser

from . import config


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _open_when_ready(port: int, url: str, timeout: float = 60) -> None:
    """Open the browser only once the dashboard answers, so the first tab never shows an error."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _port_open(port):
            webbrowser.open(url)
            return
        time.sleep(0.5)
    logging.error("dashboard did not start within %s s; see the lines above", timeout)


def main() -> None:
    ap = argparse.ArgumentParser(prog="socialauto")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="dashboard + worker (keep this running)")
    s.add_argument("--no-browser", action="store_true")
    sub.add_parser("mcp", help="MCP server for Claude (stdio)")
    sub.add_parser("status", help="print accounts and queue")
    args = ap.parse_args()
    config.ensure_dirs()

    if args.cmd == "serve":
        import uvicorn
        handlers: list[logging.Handler] = [logging.FileHandler(config.LOG_PATH, encoding="utf-8")]
        if sys.stderr is None or sys.stdout is None:
            # pythonw.exe (no console): send any stray output to the log instead of crashing.
            log_file = open(config.LOG_PATH, "a", encoding="utf-8", buffering=1)
            sys.stdout = sys.stdout or log_file
            sys.stderr = sys.stderr or log_file
        else:
            handlers.append(logging.StreamHandler())
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                            handlers=handlers)
        port = config.load_settings().dashboard_port
        url = f"http://localhost:{port}"
        if _port_open(port):
            # Already running (for example a second double-click): just show it.
            logging.info("dashboard already running on %s", url)
            if not args.no_browser:
                webbrowser.open(url)
            return
        if not args.no_browser:
            threading.Thread(target=_open_when_ready, args=(port, url), daemon=True).start()
        try:
            # log_config=None: uvicorn uses the logging set up above (its default needs a console).
            uvicorn.run("socialauto.server:app", host="127.0.0.1", port=port, log_level="warning",
                        log_config=None)
        except BaseException:
            logging.exception("dashboard stopped with an error")
            raise
    elif args.cmd == "mcp":
        from .mcp_server import main as run
        run()
    elif args.cmd == "status":
        from . import db, scheduler
        print(json.dumps({"worker_running": scheduler.worker_alive(),
                          "users": {u["username"]: [f"{x['platform']}: {x['name']}" for x in db.list_accounts(u["id"])]
                                    for u in db.list_users()},
                          "posts": db.list_posts(limit=20)}, indent=2, default=str))


if __name__ == "__main__":
    main()
