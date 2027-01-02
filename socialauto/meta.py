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

_pending_states: dict[str, tuple[float, int]] = {}   # state -> (started, app user id)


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


def _user_key(login_id: str) -> str:
    return f"meta_user_token:{login_id}"


def _pages_key(login_id: str) -> str:
    return f"meta_pages:{login_id}"     # {page id: page token} for every Page of this sign-in


def migrate_secrets() -> None:
    """Move the tokens of older versions (one Meta sign-in) to the admin's migrated sign-in."""
    old = vault.get_secret("meta_user_token")
    if old is None or not db.get_login(db.LEGACY_META):
        return
    vault.set_secret(_user_key(db.LEGACY_META), old)
    pages = {}
    for acc in db.list_accounts(db.ADMIN_ID, "facebook"):
        tok = vault.get_secret(f"fb_page_token:{acc['account_id']}")
        if tok is not None:
            pages[acc["account_id"]] = tok
    vault.set_secret(_pages_key(db.LEGACY_META), pages)
    for page_id in pages:                      # delete the old copies only once the new ones are saved
        vault.delete_secret(f"fb_page_token:{page_id}")
    vault.delete_secret("meta_user_token")


def start(redirect_uri: str, user_id: int) -> str:
    app = vault.get_secret("meta_app")
    if not app:
        raise RuntimeError("Add the Meta app ID and secret first.")
    state = pysecrets.token_urlsafe(24)
    _pending_states[state] = (time.time(), user_id)
    params = {"client_id": app["app_id"], "redirect_uri": redirect_uri, "state": state, "response_type": "code"}
    if app.get("config_id"):           # Facebook Login for Business configuration
        params["config_id"] = app["config_id"]
    else:
        params["scope"] = ",".join(SCOPES)
    req = requests.Request("GET", f"https://www.facebook.com/{version()}/dialog/oauth", params=params).prepare()
    return req.url


def finish(state: str, code: str, redirect_uri: str, user_id: int) -> list[str]:
    started, owner = _pending_states.pop(state, (0.0, None))
    if owner != user_id or time.time() - started > 900:
        raise RuntimeError("Sign-in session expired or invalid. Start the Meta connection again.")
    app = vault.get_secret("meta_app")
    short = check(requests.get(graph_url("oauth/access_token"), params={
        "client_id": app["app_id"], "client_secret": app["app_secret"],
        "redirect_uri": redirect_uri, "code": code}, timeout=60))["access_token"]
    long = check(requests.get(graph_url("oauth/access_token"), params={
        "grant_type": "fb_exchange_token", "client_id": app["app_id"],
        "client_secret": app["app_secret"], "fb_exchange_token": short}, timeout=60))["access_token"]
    me = get("me", long, fields="id,name")
    # The same Facebook person signed in again: refresh that sign-in instead of adding a second one.
    login_id = next((l["id"] for l in db.list_logins(user_id, "meta") if l["ext_id"] == me["id"]), None)
    if login_id:
        db.update_login(login_id, me.get("name", "Facebook"))
    else:
        login_id = db.add_login(user_id, "meta", me.get("name", "Facebook"), ext_id=me["id"])
    vault.set_secret(_user_key(login_id), long)
    return refresh_login(login_id)


def refresh_login(login_id: str) -> list[str]:
    login = db.get_login(login_id)
    user_token = vault.get_secret(_user_key(login_id))
    if not login or not user_token:
        raise RuntimeError("This Meta sign-in is gone. Add the account again in the dashboard.")
    data = get("me/accounts", user_token,
               fields="id,name,access_token,instagram_business_account{id,username}", limit=100)
    db.remove_login_accounts(login_id)
    names = []
    vault.set_secret(_pages_key(login_id), {pg["id"]: pg["access_token"] for pg in data.get("data", [])})
    for page in data.get("data", []):
        db.upsert_account(login["user_id"], login_id, "facebook", page["id"], page["name"])
        names.append(f"Facebook Page: {page['name']}")
        ig = page.get("instagram_business_account")
        if ig:
            db.upsert_account(login["user_id"], login_id, "instagram", ig["id"], ig.get("username", ig["id"]),
                              {"page_id": page["id"]})
            names.append(f"Instagram: @{ig.get('username', ig['id'])}")
    return names


def page_token(login_id: str, page_id: str) -> str:
    tok = (vault.get_secret(_pages_key(login_id)) or {}).get(page_id)
    if not tok:
        raise RuntimeError(f"No token for Facebook Page {page_id}. Add the account again in the dashboard.")
    return tok


def remove_login(login_id: str) -> None:
    vault.delete_secret(_pages_key(login_id))
    vault.delete_secret(_user_key(login_id))
    db.delete_login(login_id)
