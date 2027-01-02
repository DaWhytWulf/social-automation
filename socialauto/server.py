"""Local dashboard (127.0.0.1 only): sign in, connect accounts, see the queue. Also runs the worker."""
from __future__ import annotations

import html
import logging
import os
import re
import secrets as pysecrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import config, db, google_auth, media, meta, scheduler
from .meta import redact

log = logging.getLogger("socialauto")
SESSION_TOKEN = pysecrets.token_urlsafe(32)   # new each start; only the served page knows it (anti-CSRF)
COOKIE = "sa_session"                          # who is signed in (see ADR-003)
SESSION_DAYS = 14
OPEN_API = {"/api/login"}                      # the only /api call allowed before signing in
SIGNED_IN_PAGES = ("/connect/", "/auth/", "/preview/")
STATIC = Path(__file__).parent / "static"
_stop = threading.Event()


def _base() -> str:
    return f"http://localhost:{config.load_settings().dashboard_port}"


@asynccontextmanager
async def lifespan(app: FastAPI):
    scheduler.migrate_secrets()
    media.ensure_media_server()
    t = threading.Thread(target=scheduler.run_worker, args=(_stop,), daemon=True, name="worker")
    t.start()
    log.info("dashboard on %s, worker started", _base())
    yield
    _stop.set()
    media.stop_tunnel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def guard(request: Request, call_next):
    # Block DNS-rebinding: only our own host names.
    port = config.load_settings().dashboard_port
    if request.headers.get("host", "") not in {f"localhost:{port}", f"127.0.0.1:{port}"}:
        return JSONResponse({"detail": "bad host"}, status_code=403)
    path = request.url.path
    # Block cross-site requests to the API: they must carry the token from the served page.
    if path.startswith("/api/") and request.headers.get("x-token") != SESSION_TOKEN:
        return JSONResponse({"detail": "bad token"}, status_code=403)
    request.state.user = db.session_user(request.cookies.get(COOKIE))
    if request.state.user is None:
        if path.startswith("/api/") and path not in OPEN_API:
            return JSONResponse({"detail": "Sign in first."}, status_code=401)
        if path.startswith(SIGNED_IN_PAGES):
            return RedirectResponse("/")
    resp = await call_next(request)
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    page = "index.html" if request.state.user else "login.html"
    resp = HTMLResponse((STATIC / page).read_text(encoding="utf-8").replace("__TOKEN__", SESSION_TOKEN))
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _me(request: Request) -> dict:
    return request.state.user


def _admin(request: Request) -> dict:
    user = request.state.user
    if not user or not user["is_admin"]:
        raise HTTPException(403, "Only an admin can do this.")
    return user


# ---------- signing in ----------

_fails: dict[str, tuple[int, float]] = {}      # user name -> (wrong tries in a row, locked until)
MAX_TRIES, LOCK_SECONDS = 5, 60
_NAME = re.compile(r"^[A-Za-z0-9._-]{3,32}$")


@app.post("/api/login")
def login(body: dict = Body(...)):
    name = str(body.get("username", "")).strip()
    key = name.lower()
    count, until = _fails.get(key, (0, 0.0))
    if until > time.time():
        raise HTTPException(429, f"Too many wrong tries. Wait {int(until - time.time()) + 1} seconds.")
    user = db.check_password(name, str(body.get("password", "")))
    if not user:
        count += 1
        _fails[key] = (0, time.time() + LOCK_SECONDS) if count >= MAX_TRIES else (count, 0.0)
        raise HTTPException(401, "The user name or password is wrong.")
    _fails.pop(key, None)
    token = pysecrets.token_urlsafe(32)
    db.create_session(user["id"], token, days=SESSION_DAYS)
    resp = JSONResponse({"ok": True})
    # Lax (not Strict) so the cookie comes back on the redirect from Google or Facebook sign-in.
    resp.set_cookie(COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax", path="/")
    return resp


@app.post("/api/logout")
def logout(request: Request):
    db.delete_session(request.cookies.get(COOKIE))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


def _check_new_password(pw: str) -> str:
    if len(pw) < 8:
        raise HTTPException(400, "Use a password of at least 8 characters.")
    return pw


@app.post("/api/me/password")
def change_my_password(request: Request, body: dict = Body(...)):
    me = _me(request)
    if not db.check_password(me["username"], str(body.get("current", ""))):
        raise HTTPException(400, "Your current password is wrong.")
    db.set_password(me["id"], _check_new_password(str(body.get("new", ""))))
    return logout(request)   # every session of this user ends; sign in again with the new password


# ---------- users (admins) ----------

@app.post("/api/users")
def add_user(request: Request, body: dict = Body(...)):
    _admin(request)
    name = str(body.get("username", "")).strip()
    if not _NAME.match(name):
        raise HTTPException(400, "User names are 3 to 32 letters, digits, dots, dashes or underscores.")
    try:
        user = db.create_user(name, _check_new_password(str(body.get("password", ""))),
                              is_admin=bool(body.get("is_admin")))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return user


@app.post("/api/users/{user_id}/password")
def reset_password(request: Request, user_id: int, body: dict = Body(...)):
    _admin(request)
    if not db.get_user(user_id):
        raise HTTPException(404, "No such user.")
    db.set_password(user_id, _check_new_password(str(body.get("password", ""))))
    return {"ok": True}


@app.post("/api/users/{user_id}/delete")
def remove_user(request: Request, user_id: int):
    me = _admin(request)
    if user_id == me["id"]:
        raise HTTPException(400, "You cannot remove yourself.")
    if user_id == db.ADMIN_ID:
        raise HTTPException(400, "The first admin cannot be removed.")
    if not db.get_user(user_id):
        raise HTTPException(404, "No such user.")
    logins = [db.get_login(l) for l in [x["id"] for x in db.list_logins(user_id)]]
    for login in logins:
        (google_auth if login["provider"] == "google" else meta).remove_login(login["id"])
    db.delete_user(user_id)
    return {"ok": True}


# ---------- state ----------

@app.get("/api/state")
def state(request: Request):
    me = _me(request)
    s = config.load_settings()
    accounts = db.list_accounts(me["id"])
    logins = [dict(l, accounts=[a for a in accounts if a["login_id"] == l["id"]])
              for l in db.list_logins(me["id"])]
    return {
        "me": me | {"default_password": db.is_default_password(me["id"])},
        "users": db.list_users() if me["is_admin"] else [],
        "logins": logins,
        "accounts": accounts,
        "posts": db.list_posts(limit=200, user_id=me["id"]),
        "google_client": google_auth.has_client_config(),
        "meta_app": meta.has_app(),
        "worker_running": scheduler.worker_alive(),
        "settings": {"timezone": s.timezone, "public_base_url": s.public_base_url,
                     "cloudflared_path": s.cloudflared_path},
        "redirects": {"google": f"{_base()}/auth/google/callback", "meta": f"{_base()}/auth/meta/callback"},
    }


# ---------- Google ----------

@app.post("/api/google/client")
def google_client(request: Request, body: dict = Body(...)):
    _admin(request)
    try:
        google_auth.save_client_config(body.get("json", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.get("/connect/google")
def connect_google(request: Request):
    return RedirectResponse(google_auth.start(f"{_base()}/auth/google/callback", _me(request)["id"]))


@app.get("/auth/google/callback")
def google_callback(request: Request, state: str = "", error: str = ""):
    if error:
        return HTMLResponse(f"<p>Google sign-in was cancelled: {html.escape(error)}</p><a href='/'>Back</a>")
    try:
        names = google_auth.finish(state, str(request.url).replace("127.0.0.1", "localhost"), _me(request)["id"])
    except Exception as e:  # noqa: BLE001
        log.exception("google connect failed")
        return HTMLResponse("<p>Google connection failed. The reason is in data/socialauto.log.</p>"
                            "<a href='/'>Back</a>", status_code=400)
    return RedirectResponse("/?connected=" + "; ".join(names))


# ---------- Meta ----------

@app.post("/api/meta/app")
def meta_app(request: Request, body: dict = Body(...)):
    _admin(request)
    if not body.get("app_id") or not body.get("app_secret"):
        raise HTTPException(400, "App ID and App Secret are required.")
    meta.save_app(body["app_id"], body["app_secret"], body.get("config_id", ""))
    return {"ok": True}


@app.get("/connect/meta")
def connect_meta(request: Request):
    return RedirectResponse(meta.start(f"{_base()}/auth/meta/callback", _me(request)["id"]))


@app.get("/auth/meta/callback")
def meta_callback(request: Request, state: str = "", code: str = "", error_description: str = ""):
    if not code:
        return HTMLResponse(f"<p>Meta sign-in was cancelled. {html.escape(error_description)}</p><a href='/'>Back</a>")
    try:
        names = meta.finish(state, code, f"{_base()}/auth/meta/callback", _me(request)["id"])
    except Exception as e:  # noqa: BLE001
        log.exception("meta connect failed")
        return HTMLResponse("<p>Meta connection failed. The reason is in data/socialauto.log.</p>"
                            "<a href='/'>Back</a>", status_code=400)
    return RedirectResponse("/?connected=" + "; ".join(names))


# ---------- accounts, posts, settings ----------

def _own_login(request: Request, login_id: str) -> dict:
    login = db.get_login(login_id)
    if not login or login["user_id"] != _me(request)["id"]:
        raise HTTPException(404, "No such sign-in.")
    return login


def _provider(login: dict):
    return google_auth if login["provider"] == "google" else meta


@app.post("/api/logins/{login_id}/refresh")
def refresh_login(request: Request, login_id: str):
    login = _own_login(request, login_id)
    try:
        names = _provider(login).refresh_login(login_id)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, redact(str(e)))
    return {"accounts": names}


@app.post("/api/logins/{login_id}/remove")
def remove_login(request: Request, login_id: str):
    _provider(_own_login(request, login_id)).remove_login(login_id)
    return {"ok": True}


@app.post("/api/accounts/remove")
def remove_account(request: Request, body: dict = Body(...)):
    """Disconnect one channel, Page or Instagram account. The sign-in goes when nothing is left on it."""
    me = _me(request)
    acc = db.get_account(me["id"], str(body.get("platform", "")), str(body.get("account_id", "")))
    if not acc:
        raise HTTPException(404, "No such account.")
    db.remove_account(me["id"], acc["platform"], acc["account_id"])
    if db.login_account_count(acc["login_id"]) == 0 and db.get_login(acc["login_id"]):
        _provider(db.get_login(acc["login_id"])).remove_login(acc["login_id"])
    return {"ok": True}


@app.post("/api/posts/{pid}/{action}")
def post_action(request: Request, pid: str, action: str):
    uid = _me(request)["id"]
    try:
        if action == "cancel":
            return {"message": scheduler.cancel(uid, pid)}
        if action == "retry":
            return {"message": scheduler.retry(uid, pid)}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, str(e))
    raise HTTPException(404, "unknown action")


# ---------- post editor ----------

_previews: dict[str, str] = {}          # random token -> file the page has picked (for <video>/<img>)
_dialog_lock = threading.Lock()


def _bad_request(exc: Exception) -> HTTPException:
    return HTTPException(400, redact(str(exc)))


@app.post("/api/media/browse")
def media_browse():
    """Open the Windows file dialog on this PC and return the chosen paths."""
    if not _dialog_lock.acquire(blocking=False):
        raise HTTPException(409, "A file window is already open. Look for it behind the browser.")
    try:
        import tkinter
        from tkinter import filedialog
        root = tkinter.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        exts = " ".join(f"*{e}" for e in sorted(media.VIDEO_EXT | media.IMAGE_EXT))
        paths = filedialog.askopenfilenames(parent=root, title="Choose videos or images to post",
                                            filetypes=[("Videos and images", exts), ("All files", "*.*")])
        root.destroy()
    finally:
        _dialog_lock.release()
    return {"paths": [str(Path(p)) for p in paths]}


@app.post("/api/media/inspect")
def media_inspect(body: dict = Body(...)):
    """Facts and a preview link for each file the user picked."""
    out = []
    for raw in body.get("paths", [])[:20]:
        item = {"input": raw}
        try:
            path = media.normalize_source(str(raw))
            item.update(path=path, name=Path(path).name, kind=media.kind_of(path))
        except (ValueError, OSError) as e:
            item["error"] = str(e)
            out.append(item)
            continue
        try:
            item["facts"] = media.probe(path)
        except ValueError as e:
            item["error"] = str(e)
        token = pysecrets.token_urlsafe(24)
        _previews[token] = path
        item["preview"] = f"/preview/{token}"
        out.append(item)
    return {"files": out}


@app.get("/preview/{token}")
def media_preview(token: str):
    from fastapi.responses import FileResponse
    path = _previews.get(token)
    if not path or not Path(path).is_file():
        raise HTTPException(404, "not found")
    return FileResponse(path, headers={"Cache-Control": "no-store"})


def _post_args(body: dict) -> dict:
    keys = ("caption", "captions", "facebook_format", "instagram_format")
    return {"platforms": body.get("platforms", []), "media_sources": body.get("media", []),
            **{k: body[k] for k in keys if k in body}}


@app.post("/api/check")
def check_post(body: dict = Body(...)):
    try:
        return scheduler.check(**_post_args(body))
    except (ValueError, OSError) as e:
        raise _bad_request(e)


@app.post("/api/schedule")
def schedule_post(request: Request, body: dict = Body(...)):
    extra = ("publish_at", "title", "tags", "accounts", "youtube_privacy", "made_for_kids",
             "contains_synthetic_media", "thumbnail", "link", "share_to_feed")
    try:
        return scheduler.schedule(user_id=_me(request)["id"], **_post_args(body), **{k: body[k] for k in extra if k in body})
    except (ValueError, OSError) as e:
        raise _bad_request(e)


@app.post("/api/settings")
def update_settings(request: Request, body: dict = Body(...)):
    _admin(request)
    s = config.load_settings()
    if "timezone" in body:
        try:
            ZoneInfo(body["timezone"])
        except Exception:  # noqa: BLE001
            raise HTTPException(400, "Unknown time zone name (example: Asia/Kolkata).")
        s.timezone = body["timezone"]
    if "public_base_url" in body:
        url = body["public_base_url"].strip()
        if url and not url.startswith("https://"):
            raise HTTPException(400, "The public URL must start with https://")
        s.public_base_url = url
    if "cloudflared_path" in body:
        p = body["cloudflared_path"].strip().strip('"')
        if p:
            # Only a cloudflared binary inside the tools folder may be run.
            root = os.path.realpath(config.TOOLS_DIR)
            full = os.path.realpath(p)
            if not full.startswith(root + os.sep) or os.path.basename(full).lower() not in ("cloudflared.exe", "cloudflared"):
                raise HTTPException(400, f"cloudflared.exe must be inside {config.TOOLS_DIR}.")
            if not os.path.isfile(full):
                raise HTTPException(400, "cloudflared.exe was not found there.")
            p = full
        s.cloudflared_path = p
    config.save_settings(s)
    return {"ok": True}
