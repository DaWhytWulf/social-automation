"""python -m socialauto serve | mcp | status"""
from __future__ import annotations

import argparse
import json
import logging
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
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                            handlers=[logging.FileHandler(config.LOG_PATH, encoding="utf-8"),
                                      logging.StreamHandler()])
        port = config.load_settings().dashboard_port
        if not args.no_browser:
            webbrowser.open(f"http://localhost:{port}")
        uvicorn.run("socialauto.server:app", host="127.0.0.1", port=port, log_level="warning")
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
