"""SQLite: app users, their sign-ins and accounts, and the queue of posts (no secrets here)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from . import config, passwords
from .errors import UserError

_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id         INTEGER PRIMARY KEY,
    username   TEXT NOT NULL UNIQUE COLLATE NOCASE,
    pw_hash    TEXT NOT NULL,
    is_admin   INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,         -- sha256 of the cookie value
    user_id    INTEGER NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS logins (      -- one Google or Meta sign-in; its token is in the vault
    id         TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    provider   TEXT NOT NULL,            -- google | meta
    label      TEXT NOT NULL,
    ext_id     TEXT NOT NULL DEFAULT '', -- Facebook person id (to spot a repeat sign-in)
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS accounts (
    user_id    INTEGER NOT NULL,
    login_id   TEXT NOT NULL,
    platform   TEXT NOT NULL,          -- youtube | facebook | instagram
    account_id TEXT NOT NULL,
    name       TEXT NOT NULL,
    meta       TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (user_id, platform, account_id)
);
CREATE TABLE IF NOT EXISTS posts (
    id          TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL DEFAULT 1,
    group_id    TEXT NOT NULL,
    platform    TEXT NOT NULL,
    account_id  TEXT NOT NULL,
    kind        TEXT NOT NULL,          -- text | image | video | reel | story | carousel
    media       TEXT NOT NULL DEFAULT '[]',   -- JSON list of local file paths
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
            _migrate(con)
            con.executescript(SCHEMA)
            _bootstrap(con)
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


LEGACY_GOOGLE, LEGACY_META = "google-legacy", "meta-legacy"
ADMIN_ID = 1


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def _migrate(con: sqlite3.Connection) -> None:
    """Databases from before app users: give accounts and posts to admin (user 1)."""
    old = _columns(con, "accounts")
    if old and "user_id" not in old:
        con.execute("ALTER TABLE accounts RENAME TO accounts_v1")
        con.executescript(SCHEMA)
        ts = iso(now_utc())
        for provider, login, plats in (("google", LEGACY_GOOGLE, ("youtube",)),
                                       ("meta", LEGACY_META, ("facebook", "instagram"))):
            q = ",".join("?" * len(plats))
            rows = con.execute(f"SELECT * FROM accounts_v1 WHERE platform IN ({q})", plats).fetchall()
            if rows:
                label = ", ".join(r["name"] for r in rows if r["platform"] in ("youtube", "facebook"))
                con.execute("INSERT OR IGNORE INTO logins(id, user_id, provider, label, created_at)"
                            " VALUES (?,?,?,?,?)", (login, ADMIN_ID, provider, label or provider, ts))
            for r in rows:
                con.execute("INSERT OR IGNORE INTO accounts(user_id, login_id, platform, account_id, name, meta)"
                            " VALUES (?,?,?,?,?,?)", (ADMIN_ID, login, r["platform"], r["account_id"],
                                                      r["name"], r["meta"]))
        con.execute("DROP TABLE accounts_v1")
    if "user_id" not in _columns(con, "posts") and _columns(con, "posts"):
        con.execute("ALTER TABLE posts ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1")


def _bootstrap(con: sqlite3.Connection) -> None:
    """The first start creates admin / admin (the dashboard asks to change it)."""
    if con.execute("SELECT 1 FROM users LIMIT 1").fetchone() is None:
        con.execute("INSERT INTO users(id, username, pw_hash, is_admin, created_at) VALUES (?,?,?,1,?)",
                    (ADMIN_ID, "admin", passwords.hash_password("admin"), iso(now_utc())))


# ---------- users ----------

def _user(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    return {"id": r["id"], "username": r["username"], "is_admin": bool(r["is_admin"]),
            "created_at": r["created_at"]}


def create_user(username: str, password: str, is_admin: bool = False) -> dict:
    with connect() as con:
        # Never reuse a removed user's id: their old posts keep it and must not pass to someone new.
        new_id = 1 + max(con.execute(f"SELECT COALESCE(MAX({c}), 0) FROM {t}").fetchone()[0]
                         for t, c in (("users", "id"), ("posts", "user_id"), ("accounts", "user_id"),
                                      ("logins", "user_id"), ("sessions", "user_id")))
        try:
            cur = con.execute("INSERT INTO users(id, username, pw_hash, is_admin, created_at) VALUES (?,?,?,?,?)",
                              (new_id, username, passwords.hash_password(password), int(is_admin), iso(now_utc())))
        except sqlite3.IntegrityError:
            raise UserError(f"The user name {username} is taken.") from None
        return _user(con.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone())


def get_user(user_id: int) -> dict | None:
    with connect() as con:
        return _user(con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone())


def find_user(username: str) -> dict | None:
    with connect() as con:
        return _user(con.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone())


def check_password(username: str, password: str) -> dict | None:
    """The user if the password is right, else None. Always hashes, so timing does not reveal names."""
    with connect() as con:
        r = con.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    ok = passwords.verify_password(password, r["pw_hash"] if r else _DUMMY_HASH)
    return _user(r) if (r and ok) else None


_DUMMY_HASH = passwords.hash_password("not a real password")


def list_users() -> list[dict]:
    with connect() as con:
        return [_user(r) for r in con.execute("SELECT * FROM users ORDER BY username")]


def set_password(user_id: int, password: str) -> None:
    with connect() as con:
        con.execute("UPDATE users SET pw_hash=? WHERE id=?", (passwords.hash_password(password), user_id))
        con.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))


def is_default_password(user_id: int) -> bool:
    with connect() as con:
        r = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    return bool(r) and r["username"].lower() == "admin" and passwords.verify_password("admin", r["pw_hash"])


def delete_user(user_id: int) -> list[str]:
    """Remove a user, their sessions, accounts and sign-ins, and cancel their unsent posts.
    Returns the ids of their sign-ins so the caller can delete the saved tokens."""
    with connect() as con:
        logins = [r["id"] for r in con.execute("SELECT id FROM logins WHERE user_id=?", (user_id,))]
        con.execute("UPDATE posts SET status='cancelled', updated_at=? WHERE user_id=? AND status='queued'",
                    (iso(now_utc()), user_id))
        for table in ("sessions", "accounts", "logins"):
            con.execute(f"DELETE FROM {table} WHERE user_id=?", (user_id,))
        con.execute("DELETE FROM users WHERE id=?", (user_id,))
    return logins


# ---------- sessions ----------

def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(user_id: int, token: str, days: int = 14) -> None:
    with connect() as con:
        con.execute("DELETE FROM sessions WHERE expires_at < ?", (iso(now_utc()),))
        con.execute("INSERT INTO sessions(token_hash, user_id, expires_at) VALUES (?,?,?)",
                    (_hash_token(token), user_id, iso(now_utc() + timedelta(days=days))))


def session_user(token: str | None) -> dict | None:
    if not token:
        return None
    with connect() as con:
        r = con.execute("SELECT u.*, s.expires_at FROM sessions s JOIN users u ON u.id = s.user_id "
                        "WHERE s.token_hash=?", (_hash_token(token),)).fetchone()
    if r is None or parse_iso(r["expires_at"]) < now_utc():
        return None
    return _user(r)


def delete_session(token: str | None) -> None:
    if token:
        with connect() as con:
            con.execute("DELETE FROM sessions WHERE token_hash=?", (_hash_token(token),))


# ---------- sign-ins (logins) ----------

def add_login(user_id: int, provider: str, label: str, ext_id: str = "") -> str:
    lid = f"{provider}-{uuid.uuid4().hex[:10]}"
    with connect() as con:
        con.execute("INSERT INTO logins(id, user_id, provider, label, ext_id, created_at) VALUES (?,?,?,?,?,?)",
                    (lid, user_id, provider, label, ext_id, iso(now_utc())))
    return lid


def update_login(login_id: str, label: str) -> None:
    with connect() as con:
        con.execute("UPDATE logins SET label=? WHERE id=?", (label, login_id))


def get_login(login_id: str) -> dict | None:
    with connect() as con:
        r = con.execute("SELECT * FROM logins WHERE id=?", (login_id,)).fetchone()
        return dict(r) if r else None


def list_logins(user_id: int, provider: str | None = None) -> list[dict]:
    q, args = "SELECT * FROM logins WHERE user_id=?", [user_id]
    if provider:
        q += " AND provider=?"
        args.append(provider)
    with connect() as con:
        return [dict(r) for r in con.execute(q + " ORDER BY created_at", args)]


def delete_login(login_id: str) -> None:
    with connect() as con:
        con.execute("DELETE FROM accounts WHERE login_id=?", (login_id,))
        con.execute("DELETE FROM logins WHERE id=?", (login_id,))


# ---------- accounts ----------

def upsert_account(user_id: int, login_id: str, platform: str, account_id: str, name: str,
                   meta: dict | None = None) -> None:
    with connect() as con:
        con.execute(
            "INSERT INTO accounts(user_id, login_id, platform, account_id, name, meta) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(user_id, platform, account_id) DO UPDATE SET login_id=excluded.login_id,"
            " name=excluded.name, meta=excluded.meta",
            (user_id, login_id, platform, account_id, name, json.dumps(meta or {})),
        )


def list_accounts(user_id: int, platform: str | None = None) -> list[dict]:
    q, args = "SELECT * FROM accounts WHERE user_id=?", [user_id]
    if platform:
        q += " AND platform=?"
        args.append(platform)
    with connect() as con:
        return [_row(r) for r in con.execute(q + " ORDER BY platform, name", args)]


def get_account(user_id: int, platform: str, account_id: str) -> dict | None:
    with connect() as con:
        return _row(con.execute("SELECT * FROM accounts WHERE user_id=? AND platform=? AND account_id=?",
                                (user_id, platform, account_id)).fetchone())


def remove_account(user_id: int, platform: str, account_id: str) -> None:
    with connect() as con:
        con.execute("DELETE FROM accounts WHERE user_id=? AND platform=? AND account_id=?",
                    (user_id, platform, account_id))


def remove_login_accounts(login_id: str) -> None:
    with connect() as con:
        con.execute("DELETE FROM accounts WHERE login_id=?", (login_id,))


def login_account_count(login_id: str) -> int:
    with connect() as con:
        return con.execute("SELECT COUNT(*) FROM accounts WHERE login_id=?", (login_id,)).fetchone()[0]


# ---------- posts ----------

def add_post(*, user_id: int, group_id: str, platform: str, account_id: str, kind: str, media: list[str],
             title: str, caption: str, options: dict, publish_at: datetime) -> dict:
    pid = uuid.uuid4().hex[:12]
    ts = iso(now_utc())
    with connect() as con:
        con.execute(
            "INSERT INTO posts(id, user_id, group_id, platform, account_id, kind, media, title, caption, options,"
            " publish_at, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, user_id, group_id, platform, account_id, kind, json.dumps(media), title, caption,
             json.dumps(options), iso(publish_at), "queued", ts, ts),
        )
    return get_post(pid)


def get_post(pid: str) -> dict | None:
    with connect() as con:
        return _row(con.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone())


def list_posts(status: str | None = None, group_id: str | None = None, limit: int = 100,
               user_id: int | None = None) -> list[dict]:
    """user_id=None lists every user's posts (the worker); the dashboard and Claude pass one."""
    q, args = "SELECT * FROM posts WHERE 1=1", []
    if user_id is not None:
        q += " AND user_id=?"
        args.append(user_id)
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
