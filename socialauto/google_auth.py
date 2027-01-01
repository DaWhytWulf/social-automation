"""Google OAuth (YouTube + Drive) with a loopback redirect to the local dashboard."""
from __future__ import annotations

import json
import os
import secrets as pysecrets

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build

from . import db, vault

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
]

_pending: dict[str, Flow] = {}

# oauthlib refuses plain http; the redirect only ever goes to 127.0.0.1/localhost.
os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")


def save_client_config(raw_json: str) -> None:
    cfg = json.loads(raw_json)
    if "installed" not in cfg and "web" not in cfg:
        raise ValueError("This is not a Google OAuth client JSON (needs an 'installed' or 'web' section).")
    vault.set_secret("google_client", cfg)


def has_client_config() -> bool:
    return vault.get_secret("google_client") is not None


def start(redirect_uri: str) -> str:
    cfg = vault.get_secret("google_client")
    if not cfg:
        raise RuntimeError("Add the Google OAuth client JSON first.")
    flow = Flow.from_client_config(cfg, scopes=SCOPES, redirect_uri=redirect_uri)
    state = pysecrets.token_urlsafe(24)
    url, _ = flow.authorization_url(access_type="offline", prompt="consent",
                                    include_granted_scopes="true", state=state)
    _pending[state] = flow
    return url


def finish(state: str, authorization_response: str) -> list[str]:
    flow = _pending.pop(state, None)
    if flow is None:
        raise RuntimeError("Sign-in session expired. Start the Google connection again.")
    flow.fetch_token(authorization_response=authorization_response)
    creds = flow.credentials
    vault.set_secret("google_token", json.loads(creds.to_json()))
    return refresh_accounts()


def credentials() -> Credentials:
    data = vault.get_secret("google_token")
    if not data:
        raise RuntimeError("Google is not connected. Open the dashboard and connect Google.")
    creds = Credentials.from_authorized_user_info(data, SCOPES)
    if not creds.valid:
        creds.refresh(Request())
        vault.set_secret("google_token", json.loads(creds.to_json()))
    return creds


def youtube():
    return build("youtube", "v3", credentials=credentials(), cache_discovery=False)


def drive():
    return build("drive", "v3", credentials=credentials(), cache_discovery=False)


def refresh_accounts() -> list[str]:
    resp = youtube().channels().list(part="snippet", mine=True).execute()
    db.remove_accounts("youtube")
    names = []
    for ch in resp.get("items", []):
        db.upsert_account("youtube", ch["id"], ch["snippet"]["title"])
        names.append(f"YouTube: {ch['snippet']['title']}")
    about = drive().about().get(fields="user(displayName)").execute()
    db.remove_accounts("google_drive")
    db.upsert_account("google_drive", "me", about["user"]["displayName"])
    names.append(f"Google Drive: {about['user']['displayName']}")
    return names


def disconnect() -> None:
    vault.delete_secret("google_token")
    db.remove_accounts("youtube")
    db.remove_accounts("google_drive")
