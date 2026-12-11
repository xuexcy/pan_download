from __future__ import annotations

import json
import os
import time
from typing import Any

from .config import DATA_DIR

PATH = DATA_DIR / "tianyi_sessions.json"


def _read() -> dict[str, Any]:
    try:
        return json.loads(PATH.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def _write(data: dict[str, Any]) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(PATH)


MIN_KEY = 16


def load(key: str) -> dict[str, Any]:
    value = dict(_read().get(key) or {})
    if len(str(value.get("session_key") or "")) < MIN_KEY:
        return {}
    return value


def save(key: str, session: dict[str, Any]) -> None:
    data = _read()
    payload = {
        "session_key": str(session.get("session_key") or ""),
        "session_secret": str(session.get("session_secret") or ""),
        "family_session_key": str(session.get("family_session_key") or ""),
        "family_session_secret": str(session.get("family_session_secret") or ""),
        "at": int(time.time()),
    }
    if len(payload["session_key"]) < MIN_KEY:
        return
    data[key] = payload
    _write(data)


def clear(key: str) -> None:
    data = _read()
    if data.pop(key, None) is not None:
        _write(data)
