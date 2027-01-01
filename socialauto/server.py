"""Local dashboard (127.0.0.1 only): connect accounts, see the queue. Also runs the worker."""
from __future__ import annotations

import html
import logging
import os
import secrets as pysecrets
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import config, db, google_auth, media, meta, scheduler
from .meta import redact

log = logging.getLogger("socialauto")
SESSION_TOKEN = pysecrets.token_urlsafe(32)   # new each start; only the served page knows it
STATIC = Path(__file__).parent / "static"
_stop = threading.Event()


def _base() -> str:
    return f"http://localhost:{config.load_settings().dashboard_port}"


@asynccontextmanager
async def lifespan(app: FastAPI):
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
    # Block cross-site requests to the API: they must carry the token from the served page.
    if request.url.path.startswith("/api/") and request.headers.get("x-token") != SESSION_TOKEN:
        return JSONResponse({"detail": "bad token"}, status_code=403)
    resp = await call_next(request)
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@app.get("/", response_class=HTMLResponse)
def index():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    return html.replace("__TOKEN__", SESSION_TOKEN)


@app.get("/api/state")
def state():
    s = config.load_settings()
    return {
        "accounts": db.list_accounts(),
        "posts": db.list_posts(limit=200),
        "google_client": google_auth.has_client_config(),
        "meta_app": meta.has_app(),
        "worker_running": scheduler.worker_alive(),
        "settings": {"timezone": s.timezone, "public_base_url": s.public_base_url,
                     "cloudflared_path": s.cloudflared_path},
        "redirects": {"google": f"{_base()}/auth/google/callback", "meta": f"{_base()}/auth/meta/callback"},
    }


# ---------- Google ----------

@app.post("/api/google/client")
def google_client(body: dict = Body(...)):
    try:
        google_auth.save_client_config(body.get("json", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.get("/connect/google")
def connect_google():
    return RedirectResponse(google_auth.start(f"{_base()}/auth/google/callback"))


@app.get("/auth/google/callback")
def google_callback(request: Request, state: str = "", error: str = ""):
    if error:
        return HTMLResponse(f"<p>Google sign-in was cancelled: {html.escape(error)}</p><a href='/'>Back</a>")
    try:
        names = google_auth.finish(state, str(request.url).replace("127.0.0.1", "localhost"))
    except Exception as e:  # noqa: BLE001
        log.exception("google connect failed")
        return HTMLResponse("<p>Google connection failed. The reason is in data/socialauto.log.</p>"
                            "<a href='/'>Back</a>", status_code=400)
    return RedirectResponse("/?connected=" + "; ".join(names))


# ---------- Meta ----------

@app.post("/api/meta/app")
def meta_app(body: dict = Body(...)):
    if not body.get("app_id") or not body.get("app_secret"):
        raise HTTPException(400, "App ID and App Secret are required.")
    meta.save_app(body["app_id"], body["app_secret"], body.get("config_id", ""))
    return {"ok": True}


@app.get("/connect/meta")
def connect_meta():
    return RedirectResponse(meta.start(f"{_base()}/auth/meta/callback"))


@app.get("/auth/meta/callback")
def meta_callback(state: str = "", code: str = "", error_description: str = ""):
    if not code:
        return HTMLResponse(f"<p>Meta sign-in was cancelled. {html.escape(error_description)}</p><a href='/'>Back</a>")
    try:
        names = meta.finish(state, code, f"{_base()}/auth/meta/callback")
    except Exception as e:  # noqa: BLE001
        log.exception("meta connect failed")
        return HTMLResponse("<p>Meta connection failed. The reason is in data/socialauto.log.</p>"
                            "<a href='/'>Back</a>", status_code=400)
    return RedirectResponse("/?connected=" + "; ".join(names))


# ---------- accounts, posts, settings ----------

@app.post("/api/refresh/{which}")
def refresh(which: str):
    try:
        names = google_auth.refresh_accounts() if which == "google" else meta.refresh_accounts()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, redact(str(e)))
    return {"accounts": names}


@app.post("/api/disconnect/{which}")
def disconnect(which: str):
    (google_auth.disconnect if which == "google" else meta.disconnect)()
    return {"ok": True}


@app.post("/api/posts/{pid}/{action}")
def post_action(pid: str, action: str):
    try:
        if action == "cancel":
            return {"message": scheduler.cancel(pid)}
        if action == "retry":
            return {"message": scheduler.retry(pid)}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, str(e))
    raise HTTPException(404, "unknown action")


@app.post("/api/settings")
def update_settings(body: dict = Body(...)):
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
