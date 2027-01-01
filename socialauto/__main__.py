"""python -m socialauto serve | mcp | status"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import webbrowser

from . import config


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
        if sys.stderr is None or sys.stdout is None:
            # pythonw.exe (no console): send any stray output to the log instead of crashing.
            log_file = open(config.LOG_PATH, "a", encoding="utf-8", buffering=1)
            sys.stdout = sys.stdout or log_file
            sys.stderr = sys.stderr or log_file
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                            handlers=[logging.FileHandler(config.LOG_PATH, encoding="utf-8"),
                                      logging.StreamHandler()])
        port = config.load_settings().dashboard_port
        if not args.no_browser:
            webbrowser.open(f"http://localhost:{port}")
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
                          "accounts": db.list_accounts(),
                          "posts": db.list_posts(limit=20)}, indent=2, default=str))


if __name__ == "__main__":
    main()
