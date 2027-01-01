"""Meta (Facebook Pages + Instagram) login and a small Graph API helper."""
from __future__ import annotations

import re
import secrets as pysecrets
import time
from typing import Any

import requests

from . import config, db, vault

SCOPES = [
    "pages_show_list", "pages_read_engagement", "pages_manage_posts", "publish_video",
    "instagram_basic", "instagram_content_publish", "business_management",
]

_pending_states: dict[str, float] = {}


class GraphError(RuntimeError):
    pass


def version() -> str:
    return config.load_settings().graph_version


def graph_url(path: str, video: bool = False) -> str:
    host = "graph-video.facebook.com" if video else "graph.facebook.com"
    return f"https://{host}/{version()}/{path.lstrip('/')}"


def check(resp: requests.Response) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        data = {"raw": resp.text[:500]}
    if resp.status_code >= 400 or (isinstance(data, dict) and "error" in data):
        err = data.get("error", data) if isinstance(data, dict) else data
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        raise GraphError(f"Meta API {resp.status_code}: {msg}")
    return data


# Tokens go in the Authorization header, never the URL, so they cannot leak into error messages or logs.
def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def get(path: str, token: str, **params: Any) -> dict:
    return check(requests.get(graph_url(path), params=params, headers=_auth(token), timeout=60))


def post(path: str, token: str, video: bool = False, files: Any = None, **data: Any) -> dict:
    return check(requests.post(graph_url(path, video), data=data, files=files, headers=_auth(token), timeout=600))


def delete(path: str, token: str) -> dict:
    return check(requests.delete(graph_url(path), headers=_auth(token), timeout=60))


_SECRET_RE = re.compile(r"(access_token|client_secret|fb_exchange_token|code|input_token)=[^&\s'\"]+", re.I)


def redact(text: str) -> str:
    """Strip token-like query values from error text before it is stored or logged."""
    text = _SECRET_RE.sub(r"\1=[hidden]", text)
    return re.sub(r"(Bearer|OAuth)\s+[A-Za-z0-9._-]{20,}", r"\1 [hidden]", text)


# ---------- login ----------

def save_app(app_id: str, app_secret: str, config_id: str = "") -> None:
    vault.set_secret("meta_app", {"app_id": app_id.strip(), "app_secret": app_secret.strip(),
                                  "config_id": config_id.strip()})


def has_app() -> bool:
    return vault.get_secret("meta_app") is not None


def start(redirect_uri: str) -> str:
    app = vault.get_secret("meta_app")
    if not app:
        raise RuntimeError("Add the Meta app ID and secret first.")
    state = pysecrets.token_urlsafe(24)
    _pending_states[state] = time.time()
    params = {"client_id": app["app_id"], "redirect_uri": redirect_uri, "state": state, "response_type": "code"}
    if app.get("config_id"):           # Facebook Login for Business configuration
        params["config_id"] = app["config_id"]
    else:
        params["scope"] = ",".join(SCOPES)
    req = requests.Request("GET", f"https://www.facebook.com/{version()}/dialog/oauth", params=params).prepare()
    return req.url


def finish(state: str, code: str, redirect_uri: str) -> list[str]:
    started = _pending_states.pop(state, None)
    if started is None or time.time() - started > 900:
        raise RuntimeError("Sign-in session expired or invalid. Start the Meta connection again.")
    app = vault.get_secret("meta_app")
    short = check(requests.get(graph_url("oauth/access_token"), params={
        "client_id": app["app_id"], "client_secret": app["app_secret"],
        "redirect_uri": redirect_uri, "code": code}, timeout=60))["access_token"]
    long = check(requests.get(graph_url("oauth/access_token"), params={
        "grant_type": "fb_exchange_token", "client_id": app["app_id"],
        "client_secret": app["app_secret"], "fb_exchange_token": short}, timeout=60))["access_token"]
    vault.set_secret("meta_user_token", long)
    return refresh_accounts()


def refresh_accounts() -> list[str]:
    user_token = vault.get_secret("meta_user_token")
    if not user_token:
        raise RuntimeError("Meta is not connected.")
    data = get("me/accounts", user_token,
               fields="id,name,access_token,instagram_business_account{id,username}", limit=100)
    db.remove_accounts("facebook")
    db.remove_accounts("instagram")
    names = []
    for page in data.get("data", []):
        vault.set_secret(f"fb_page_token:{page['id']}", page["access_token"])
        db.upsert_account("facebook", page["id"], page["name"])
        names.append(f"Facebook Page: {page['name']}")
        ig = page.get("instagram_business_account")
        if ig:
            db.upsert_account("instagram", ig["id"], ig.get("username", ig["id"]), {"page_id": page["id"]})
            names.append(f"Instagram: @{ig.get('username', ig['id'])}")
    return names


def page_token(page_id: str) -> str:
    tok = vault.get_secret(f"fb_page_token:{page_id}")
    if not tok:
        raise RuntimeError(f"No token for Facebook Page {page_id}. Reconnect Meta in the dashboard.")
    return tok


def ig_token(ig_id: str) -> str:
    for acc in db.list_accounts("instagram"):
        if acc["account_id"] == ig_id:
            return page_token(acc["meta"]["page_id"])
    raise RuntimeError(f"Instagram account {ig_id} is not connected.")


def disconnect() -> None:
    for acc in db.list_accounts("facebook"):
        vault.delete_secret(f"fb_page_token:{acc['account_id']}")
    vault.delete_secret("meta_user_token")
    db.remove_accounts("facebook")
    db.remove_accounts("instagram")
