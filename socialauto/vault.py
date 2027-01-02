"""Secret storage in Windows Credential Manager via keyring.

Windows caps one credential at 2560 bytes, so large values are split into numbered chunks.
"""
from __future__ import annotations

import json
import os
from typing import Any

import keyring

# A test copy can use its own store: SOCIALAUTO_VAULT=social-automation-test
SERVICE = os.environ.get("SOCIALAUTO_VAULT", "social-automation")
CHUNK = 1200  # characters; keyring stores UTF-16 on Windows, so 1200 chars stays under 2560 bytes


def set_secret(name: str, value: Any) -> None:
    text = json.dumps(value)
    delete_secret(name)
    parts = [text[i:i + CHUNK] for i in range(0, len(text), CHUNK)] or [""]
    keyring.set_password(SERVICE, f"{name}#n", str(len(parts)))
    for i, part in enumerate(parts):
        keyring.set_password(SERVICE, f"{name}#{i}", part)


def get_secret(name: str, default: Any = None) -> Any:
    n = keyring.get_password(SERVICE, f"{name}#n")
    if n is None:
        return default
    text = "".join(keyring.get_password(SERVICE, f"{name}#{i}") or "" for i in range(int(n)))
    return json.loads(text)


def delete_secret(name: str) -> None:
    n = keyring.get_password(SERVICE, f"{name}#n")
    if n is None:
        return
    for i in range(int(n)):
        try:
            keyring.delete_password(SERVICE, f"{name}#{i}")
        except keyring.errors.PasswordDeleteError:
            pass
    try:
        keyring.delete_password(SERVICE, f"{name}#n")
    except keyring.errors.PasswordDeleteError:
        pass
