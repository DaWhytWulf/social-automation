"""SQLite queue of posts and the list of connected accounts (no secrets here)."""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from . import config

_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    platform   TEXT NOT NULL,          -- youtube | facebook | instagram | google_drive
    account_id TEXT NOT NULL,
    name       TEXT NOT NULL,
    meta       TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (platform, account_id)
);
CREATE TABLE IF NOT EXISTS posts (
    id          TEXT PRIMARY KEY,
    group_id    TEXT NOT NULL,
    platform    TEXT NOT NULL,
    account_id  TEXT NOT NULL,
    kind        TEXT NOT NULL,          -- text | image | video | reel | story | carousel
    media       TEXT NOT NULL DEFAULT '[]',   -- JSON list of sources (local path or drive:<id>)
    title       TEXT NOT NULL DEFAULT '',
    caption     TEXT NOT NULL DEFAULT '',
    options     TEXT NOT NULL DEFAULT '{}',
    publish_at  TEXT NOT NULL,          -- UTC ISO 8601
    status      TEXT NOT NULL,          -- queued | processing | scheduled | published | failed | cancelled
    remote_id   TEXT,
    remote_url  TEXT,
    error       TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    next_try_at TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS posts_status ON posts(status, publish_at);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""

JSON_FIELDS = ("media", "options", "meta")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s)


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    config.ensure_dirs()
    with _lock:
        con = sqlite3.connect(config.DB_PATH, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            con.executescript(SCHEMA)
            yield con
            con.commit()
        finally:
            con.close()


def _row(r: sqlite3.Row | None) -> dict[str, Any] | None:
    if r is None:
        return None
    d = dict(r)
    for f in JSON_FIELDS:
        if f in d and isinstance(d[f], str):
            d[f] = json.loads(d[f])
    return d


# ---------- accounts ----------

def upsert_account(platform: str, account_id: str, name: str, meta: dict | None = None) -> None:
    with connect() as con:
        con.execute(
            "INSERT INTO accounts(platform, account_id, name, meta) VALUES (?,?,?,?) "
            "ON CONFLICT(platform, account_id) DO UPDATE SET name=excluded.name, meta=excluded.meta",
            (platform, account_id, name, json.dumps(meta or {})),
        )


def list_accounts(platform: str | None = None) -> list[dict]:
    with connect() as con:
        if platform:
            rows = con.execute("SELECT * FROM accounts WHERE platform=? ORDER BY name", (platform,))
        else:
            rows = con.execute("SELECT * FROM accounts ORDER BY platform, name")
        return [_row(r) for r in rows]


def remove_accounts(platform: str) -> None:
    with connect() as con:
        con.execute("DELETE FROM accounts WHERE platform=?", (platform,))


# ---------- posts ----------

def add_post(*, group_id: str, platform: str, account_id: str, kind: str, media: list[str],
             title: str, caption: str, options: dict, publish_at: datetime) -> dict:
    pid = uuid.uuid4().hex[:12]
    ts = iso(now_utc())
    with connect() as con:
        con.execute(
            "INSERT INTO posts(id, group_id, platform, account_id, kind, media, title, caption, options,"
            " publish_at, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, group_id, platform, account_id, kind, json.dumps(media), title, caption,
             json.dumps(options), iso(publish_at), "queued", ts, ts),
        )
    return get_post(pid)


def get_post(pid: str) -> dict | None:
    with connect() as con:
        return _row(con.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone())


def list_posts(status: str | None = None, group_id: str | None = None, limit: int = 100) -> list[dict]:
    q, args = "SELECT * FROM posts WHERE 1=1", []
    if status:
        q += " AND status=?"
        args.append(status)
    if group_id:
        q += " AND group_id=?"
        args.append(group_id)
    q += " ORDER BY publish_at DESC LIMIT ?"
    args.append(limit)
    with connect() as con:
        return [_row(r) for r in con.execute(q, args)]


def update_post(pid: str, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = iso(now_utc())
    for f in JSON_FIELDS:
        if f in fields and not isinstance(fields[f], str):
            fields[f] = json.dumps(fields[f])
    cols = ", ".join(f"{k}=?" for k in fields)
    with connect() as con:
        con.execute(f"UPDATE posts SET {cols} WHERE id=?", (*fields.values(), pid))


def claim_post(pid: str) -> bool:
    """Atomically move a queued post to processing. Returns False if someone else took it."""
    with connect() as con:
        cur = con.execute(
            "UPDATE posts SET status='processing', updated_at=? WHERE id=? AND status='queued'",
            (iso(now_utc()), pid),
        )
        return cur.rowcount == 1


def queued_posts() -> list[dict]:
    with connect() as con:
        return [_row(r) for r in con.execute("SELECT * FROM posts WHERE status='queued' ORDER BY publish_at")]


def reset_stuck() -> int:
    """After a crash, posts left in 'processing' go back to the queue."""
    with connect() as con:
        cur = con.execute(
            "UPDATE posts SET status='queued', error='Worker restarted during upload; retried' "
            "WHERE status='processing'"
        )
        return cur.rowcount


# ---------- key/value (worker heartbeat etc.) ----------

def kv_set(k: str, v: str) -> None:
    with connect() as con:
        con.execute("INSERT INTO kv(k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))


def kv_get(k: str) -> str | None:
    with connect() as con:
        r = con.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return r["v"] if r else None
