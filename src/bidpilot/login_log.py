"""Always-on, secret-free step logging for the browser sign-in flow.

Every login attempt appends to one dedicated rotating file —
``data/logs/login.log`` (override with the ``BIDPILOT_LOGIN_LOG`` environment
variable) — regardless of the admin logging toggle, so the question
«چرا پنجرهٔ ورود بسته نشد؟» can be answered from the file afterwards.
Lifecycle steps are additionally mirrored to the structured events
(``login_broker_*``) and, where logging is installed, to the console at INFO.

Privacy rules enforced here — a cookie value, a token, a password or a
one-time code never reaches any handler:

* call sites pass only counts and booleans for anything secret;
* every dynamic string is scrubbed with
  :func:`bidpilot.logging_utils.scrub_sensitive`;
* URLs are stripped to scheme + host + path — query strings and fragments
  can carry OAuth codes and tokens.

Everything here is best-effort: logging must never break the login itself.
"""

from __future__ import annotations

import logging
import os
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

#: dedicated file — independent of the admin logging switch
LOGIN_LOG_FILE = Path("data/logs/login.log")
MAX_BYTES = 2 * 1024 * 1024  # 2 MB
BACKUP_COUNT = 2

#: no ``bidpilot.`` prefix on purpose: DEBUG lines of this logger must stay
#: out of the events.jsonl noise filter and only land in the dedicated file.
_log = logging.getLogger("login_diag")
_log.setLevel(logging.DEBUG)

_handler: RotatingFileHandler | None = None

_URL_QUERY_RE = re.compile(r"(https?://[^\s\"'<>]+)\?[^\s\"'<>]*")


def login_log_path() -> Path:
    """Where this process appends login diagnostics."""
    override = str(os.environ.get("BIDPILOT_LOGIN_LOG") or "").strip()
    return Path(override) if override else LOGIN_LOG_FILE


def safe_url(value: Any) -> str:
    """scheme + host + path only — never a query string or a fragment."""
    text = str(value or "").strip()
    text = text.split("#", 1)[0].split("?", 1)[0]
    return text[:200]


def safe_error(exc: BaseException) -> str:
    """Exception type + message with URL queries stripped, secret-scrubbed."""
    text = f"{type(exc).__name__}: {exc}".replace("\n", " ")
    text = _URL_QUERY_RE.sub(r"\1?…", text)
    text = _scrub(text)
    return text[:300]


def _scrub(text: str) -> str:
    try:
        from .logging_utils import scrub_sensitive

        return scrub_sensitive(text)
    except Exception:  # pragma: no cover - scrubbing must never break logging
        return text


def _fmt(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "-"
    if isinstance(value, (int, float)):
        return str(value)
    text = _scrub(str(value).replace("\n", " ").strip())
    if len(text) > 160:
        text = text[:159] + "…"
    if not text:
        return "-"
    return f'"{text}"' if any(ch.isspace() for ch in text) else text


def ensure_handler() -> Path:
    """Attach the rotating file handler once; re-attach if the path changed
    or another component (e.g. the diagnostics purge) removed it."""
    global _handler
    path = login_log_path()
    try:
        wanted = os.path.abspath(str(path))
        if (
            _handler is not None
            and _handler in _log.handlers
            and os.path.abspath(_handler.baseFilename) == wanted
        ):
            return path
        if _handler is not None:
            _log.removeHandler(_handler)
            try:
                _handler.close()
            except Exception:  # pragma: no cover
                pass
            _handler = None
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:  # pragma: no cover - best effort on Windows
            pass
        handler = RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8")
        handler._bidpilot_login = True  # type: ignore[attr-defined]
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d | %(message)s", "%Y-%m-%d %H:%M:%S"))
        _log.addHandler(handler)
        _handler = handler
    except Exception:  # pragma: no cover - a broken log must not break login
        pass
    return path


def step(name: str, **fields: Any) -> None:
    """One line in the dedicated login file (DEBUG — file only, no console)."""
    try:
        ensure_handler()
        parts = [f"step={name}"]
        parts.extend(f"{key}={_fmt(value)}" for key, value in fields.items())
        _log.debug("%s", " | ".join(parts))
    except Exception:  # pragma: no cover
        pass


def lifecycle(name: str, level: int = logging.INFO, **fields: Any) -> None:
    """A key moment: the same line in the file **plus** a structured
    ``login_broker_<name>`` event (console at INFO, events.jsonl when enabled)."""
    step(name, **fields)
    try:
        from . import obs

        obs.event(f"login_broker_{name}", level, **fields)
    except Exception:  # pragma: no cover
        pass


def tail(n: int = 6) -> list[str]:
    """Last ``n`` non-empty lines of the login log — for failure reports.

    Plain text straight from the file (already secret-free by construction).
    Returns ``[]`` when the log does not exist yet.
    """
    try:
        lines = login_log_path().read_text(encoding="utf-8", errors="ignore").splitlines()
    except Exception:  # noqa: BLE001 - no log yet is not an error
        return []
    return [line for line in lines if line.strip()][-n:]


__all__ = [
    "LOGIN_LOG_FILE",
    "ensure_handler",
    "lifecycle",
    "login_log_path",
    "safe_error",
    "safe_url",
    "step",
    "tail",
]
