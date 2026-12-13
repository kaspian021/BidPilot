"""Read a Bearer JWT's claims locally — no signature check, no network.

Ponisha keeps the login in a Bearer token, not in the cookie: the `pss-at`
cookie is an encrypted blob only the site's own JavaScript can read. The token
payload carries `sub` (the account id) and `exp` (when it dies), so the bot can
learn who is logged in and when the session must be renewed without trusting
or verifying the signature. These values are used for routing and expiry only,
never as proof of identity to a third party.
"""

from __future__ import annotations

import base64
import binascii
import json
import time
from dataclasses import dataclass
from typing import Any

_BEARER_PREFIX = "bearer "


@dataclass(frozen=True)
class TokenClaims:
    """What the token says about itself (values are never logged)."""

    user_id: int | None = None
    issued_at: int | None = None
    expires_at: int | None = None
    token_id: str = ""

    def is_expired(self, *, now: float | None = None, leeway_seconds: int = 0) -> bool:
        """True when the token's own `exp` is in the past."""
        if self.expires_at is None:
            return False
        moment = time.time() if now is None else now
        return moment >= float(self.expires_at) - max(0, int(leeway_seconds))


def _b64url_decode(chunk: str) -> bytes:
    padding = "=" * (-len(chunk) % 4)
    return base64.urlsafe_b64decode(chunk + padding)


def _as_epoch(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = int(value)
    return number if number > 0 else None


def _as_user_id(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip()
    if not text.isdigit():
        return None
    number = int(text)
    return number if number > 0 else None


def decode_jwt(token: str | None) -> TokenClaims | None:
    """Decode the payload of a JWT (``header.payload.signature``).

    ``None`` means the value is not a readable JWT. The signature is not
    checked on purpose: the token already came from the site's own browser
    session, and this decode only answers "which account" and "until when".
    """
    if not token:
        return None
    parts = str(token).strip().split(".")
    if len(parts) != 3 or not all(parts):
        return None
    try:
        payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return TokenClaims(
        user_id=_as_user_id(payload.get("sub")),
        issued_at=_as_epoch(payload.get("iat")),
        expires_at=_as_epoch(payload.get("exp")),
        token_id=str(payload.get("jti") or "")[:64],
    )


def bearer_token(header_value: str | None) -> str:
    """``"Bearer abc.def.ghi"`` -> ``"abc.def.ghi"`` (empty for anything else)."""
    text = str(header_value or "").strip()
    if not text or not text.casefold().startswith(_BEARER_PREFIX):
        return ""
    return text[len(_BEARER_PREFIX) :].strip()


def token_is_expired(expires_at: int | float | None, *, now: float | None = None) -> bool:
    """True when a stored expiry (epoch seconds) is missing or already passed."""
    if not expires_at:
        return False
    moment = time.time() if now is None else now
    return moment >= float(expires_at)


def is_api_host(host: str, hosts: list[str] | tuple[str, ...] | None) -> bool:
    """Does a request host belong to the site's JSON API?"""
    wanted = [str(h).strip().casefold() for h in (hosts or []) if str(h).strip()]
    if not wanted:
        # sensible default for Next.js marketplaces: api.<site>
        return str(host or "").casefold().startswith("api.")
    name = str(host or "").casefold()
    return any(name == item or name.endswith("." + item) for item in wanted)


__all__ = [
    "TokenClaims",
    "bearer_token",
    "decode_jwt",
    "is_api_host",
    "token_is_expired",
]
