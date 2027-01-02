"""Google OAuth (YouTube) with a loopback redirect to the local dashboard."""
from __future__ import annotations

import json
import os
import secrets as pysecrets
import time

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build

from . import db, vault
from .errors import UserError

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]

_pending: dict[str, tuple[Flow, int, float]] = {}   # state -> (flow, app user id, started)

# oauthlib refuses plain http; the redirect only ever goes to 127.0.0.1/localhost.
os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")


def _token_key(login_id: str) -> str:
    return f"google_token:{login_id}"


def migrate_secrets() -> None:
    """Move the single token of older versions to the admin's migrated sign-in."""
    old = vault.get_secret("google_token")
    if old is not None and db.get_login(db.LEGACY_GOOGLE):
        if vault.get_secret(_token_key(db.LEGACY_GOOGLE)) is None:
            vault.set_secret(_token_key(db.LEGACY_GOOGLE), old)
        vault.delete_secret("google_token")


def save_client_config(raw_json: str) -> None:
    bad = UserError("This is not a Google OAuth client JSON (needs an 'installed' or 'web' section).")
    try:
        cfg = json.loads(raw_json)
    except ValueError:
        raise bad from None
    if not isinstance(cfg, dict) or ("installed" not in cfg and "web" not in cfg):
        raise bad
    vault.set_secret("google_client", cfg)


def has_client_config() -> bool:
    return vault.get_secret("google_client") is not None


def start(redirect_uri: str, user_id: int) -> str:
    cfg = vault.get_secret("google_client")
    if not cfg:
        raise RuntimeError("Add the Google OAuth client JSON first.")
    flow = Flow.from_client_config(cfg, scopes=SCOPES, redirect_uri=redirect_uri)
    state = pysecrets.token_urlsafe(24)
    # select_account: Google shows its account chooser, so a second Google account can be added.
    url, _ = flow.authorization_url(access_type="offline", prompt="select_account consent",
                                    include_granted_scopes="true", state=state)
    _pending[state] = (flow, user_id, time.time())
    return url


def finish(state: str, authorization_response: str, user_id: int) -> list[str]:
    flow, owner, started = _pending.pop(state, (None, None, 0.0))
    if flow is None or owner != user_id or time.time() - started > 900:
        raise RuntimeError("Sign-in session expired. Start the Google connection again.")
    flow.fetch_token(authorization_response=authorization_response)
    token = json.loads(flow.credentials.to_json())
    channels = _channels(Credentials.from_authorized_user_info(token, SCOPES))
    if not channels:
        raise RuntimeError("That Google account has no YouTube channel.")
    ids = {c["id"] for c in channels}
    # The same channel signed in again: refresh that sign-in instead of adding a second one.
    login_id = next((a["login_id"] for a in db.list_accounts(user_id, "youtube") if a["account_id"] in ids), None)
    label = ", ".join(c["snippet"]["title"] for c in channels)
    if login_id:
        db.update_login(login_id, label)
    else:
        login_id = db.add_login(user_id, "google", label)
    vault.set_secret(_token_key(login_id), token)
    return _store(user_id, login_id, channels)


def credentials(login_id: str) -> Credentials:
    data = vault.get_secret(_token_key(login_id))
    if not data:
        raise RuntimeError("This Google sign-in is gone. Open the dashboard and add the channel again.")
    creds = Credentials.from_authorized_user_info(data, SCOPES)
    if not creds.valid:
        creds.refresh(Request())
        vault.set_secret(_token_key(login_id), json.loads(creds.to_json()))
    return creds


def youtube(login_id: str):
    return build("youtube", "v3", credentials=credentials(login_id), cache_discovery=False)


def _channels(creds: Credentials) -> list[dict]:
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    return yt.channels().list(part="snippet", mine=True).execute().get("items", [])


def _store(user_id: int, login_id: str, channels: list[dict]) -> list[str]:
    db.remove_login_accounts(login_id)
    for ch in channels:
        db.upsert_account(user_id, login_id, "youtube", ch["id"], ch["snippet"]["title"])
    return [f"YouTube: {ch['snippet']['title']}" for ch in channels]


def refresh_login(login_id: str) -> list[str]:
    login = db.get_login(login_id)
    return _store(login["user_id"], login_id, _channels(credentials(login_id)))


def remove_login(login_id: str) -> None:
    vault.delete_secret(_token_key(login_id))
    db.delete_login(login_id)
