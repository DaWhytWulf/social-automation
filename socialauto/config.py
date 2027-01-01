"""Paths and non-secret settings. Secrets live in Windows Credential Manager (see vault.py)."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("SOCIALAUTO_DATA", ROOT / "data"))
CACHE_DIR = DATA_DIR / "cache"
DB_PATH = DATA_DIR / "socialauto.db"
SETTINGS_PATH = DATA_DIR / "settings.json"
LOG_PATH = DATA_DIR / "socialauto.log"
# Helper binaries (cloudflared) must live here; matches the install rule for this PC.
TOOLS_DIR = Path(os.environ.get("SOCIALAUTO_TOOLS", r"D:\Claude\Claude Code Skills\tools"))


@dataclass
class Settings:
    graph_version: str = "v27.0"          # Meta Graph API version (docs checked 2027-01-01)
    timezone: str = "Asia/Kolkata"        # used when a publish time has no offset
    dashboard_port: int = 8765            # dashboard + OAuth callbacks, 127.0.0.1 only
    media_port: int = 8766                # one-time media links for Instagram images, 127.0.0.1 only
    public_base_url: str = ""             # fixed public URL that forwards to media_port (optional)
    cloudflared_path: str = ""            # path to cloudflared.exe for an on-demand quick tunnel (optional)
    youtube_category_id: str = "22"       # People & Blogs
    worker_interval_sec: int = 20
    max_attempts: int = 3
    extra: dict = field(default_factory=dict)


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)


def load_settings() -> Settings:
    ensure_dirs()
    if SETTINGS_PATH.exists():
        raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        known = {k: v for k, v in raw.items() if k in Settings.__dataclass_fields__}
        return Settings(**known)
    s = Settings()
    save_settings(s)
    return s


def save_settings(s: Settings) -> None:
    ensure_dirs()
    SETTINGS_PATH.write_text(json.dumps(asdict(s), indent=2), encoding="utf-8")
