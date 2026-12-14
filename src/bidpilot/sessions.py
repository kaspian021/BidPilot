"""Per-user, per-site browser session files.

One file per Telegram user and per site, under a git-ignored ``data/`` folder
(``data/sessions/<site>/<user>.json``). The file is the browser's own storage
state: cookies plus ``localStorage``. It is written with ``0600`` and replaced
atomically.

Nothing here is site-specific: a site never reads or writes these files
directly. The market code keeps using :mod:`bidpilot.credentials`; the login
service copies the cookie header or the token from this state into that store.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

#: user id used by the CLI when no Telegram id is given
DEFAULT_USER_ID = "local"
_SITE_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
_USER_KEY = re.compile(r"[^A-Za-z0-9_.-]+")


def _root() -> Path:
    return Path(os.environ.get("BIDPILOT_SESSION_DIR") or "data/sessions")


def user_key(user_id: str | int | None) -> str:
    """A safe file name for one user id (never empty)."""
    text = _USER_KEY.sub("_", str(user_id or "").strip())[:64]
    return text or DEFAULT_USER_ID


def session_path(site: str, user_id: str | int | None, *, root: Path | None = None) -> Path:
    """``<root>/<site>/<user>.json`` — one file per user and site."""
    name = str(site or "").strip().lower()
    if not _SITE_KEY.match(name):
        raise ValueError("invalid site name for a session file")
    return (root or _root()) / name / f"{user_key(user_id)}.json"


def write_storage_state(
    site: str, user_id: str | int | None, state: dict[str, Any], *, root: Path | None = None
) -> Path:
    """Write one browser storage state atomically; the parent stays private."""
    path = session_path(site, user_id, root=root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(prefix=".session-", suffix=".tmp", dir=path.parent)
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return path


def read_storage_state(
    site: str, user_id: str | int | None, *, root: Path | None = None
) -> dict[str, Any] | None:
    path = session_path(site, user_id, root=root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def delete_storage_state(site: str, user_id: str | int | None, *, root: Path | None = None) -> bool:
    path = session_path(site, user_id, root=root)
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def _hosts(base_url: str) -> set[str]:
    host = (urlsplit(str(base_url or "")).hostname or "").casefold()
    return {host, host.lstrip(".")} if host else set()


def cookies_for(state: dict[str, Any] | None, base_url: str, names: tuple[str, ...] = ()) -> dict[str, str]:
    """Cookies of this site's domain from one storage state."""
    if not isinstance(state, dict):
        return {}
    hosts = _hosts(base_url)
    result: dict[str, str] = {}
    for cookie in state.get("cookies") or []:
        if not isinstance(cookie, dict):
            continue
        name = str(cookie.get("name") or "").strip()
        value = str(cookie.get("value") or "")
        domain = str(cookie.get("domain") or "").casefold().lstrip(".")
        if not name or not hosts:
            continue
        if hosts and not any(domain == host or host.endswith("." + domain) for host in hosts):
            continue
        if names and name not in names:
            continue
        result[name] = value
    return result


def cookie_header(state: dict[str, Any] | None, base_url: str, names: tuple[str, ...] = ()) -> str:
    """``"name=value; name2=value2"`` for this site, or ``""``."""
    cookies = cookies_for(state, base_url, names)
    return "; ".join(f"{key}={value}" for key, value in cookies.items())


def local_storage_value(state: dict[str, Any] | None, key: str) -> str:
    """The value of one ``localStorage`` key in any origin of this state."""
    if not isinstance(state, dict) or not key:
        return ""
    for origin in state.get("origins") or []:
        if not isinstance(origin, dict):
            continue
        for item in origin.get("localStorage") or []:
            if isinstance(item, dict) and str(item.get("name") or "") == key:
                return str(item.get("value") or "").strip()
    return ""


__all__ = [
    "DEFAULT_USER_ID",
    "cookie_header",
    "cookies_for",
    "delete_storage_state",
    "local_storage_value",
    "read_storage_state",
    "session_path",
    "user_key",
    "write_storage_state",
]
