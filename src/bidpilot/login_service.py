"""Shared glue between the login broker and the rest of BidPilot.

A site supplies only ``auth.login_url`` (and ``auth.timeout_seconds`` when it
wants another limit). Everything else — opening the browser, waiting for that
site's signed-in evidence, saving the state per user, copying the cookie or
token into the existing credentials store — is generic and lives here.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import AppConfig, Secrets
from .credentials import DEFAULT_COOKIE_NAME
from .login_broker import DEFAULT_POLL_SECONDS, DEFAULT_TIMEOUT_SECONDS, LoginBroker
from .login_log import lifecycle, safe_error, safe_url, step
from .sessions import DEFAULT_USER_ID, user_key

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class LoginOutcome:
    """Result of one login attempt, safe to show the user as-is."""

    site: str
    user_id: str
    ok: bool
    message: str
    storage_path: str = ""
    auth_mode: str = "cookie"
    waited_seconds: float = 0.0
    details: dict[str, Any] = field(default_factory=dict)


def site_login_config(source: Any) -> dict[str, Any]:
    """The site's own ``auth`` block (login URL, timeout, evidence markers)."""
    try:
        block = dict(source.site_config().get("auth") or {})
    except Exception:  # noqa: BLE001 - a broken config must not crash the flow
        block = {}
    return block


def _save_session(
    store: Any,
    site: str,
    user_id: str,
    *,
    cookie_header: str,
    token: str | None,
    token_expires_at: int | None,
) -> None:
    """Write this user's session as ``users.<id>.credentials.<site>``.

    Always per user: no owner fallback, no machine-wide key, so two users can
    never share one session. The market and bid code read the same object.
    """
    from datetime import datetime, timezone

    prefix = f"users.{str(user_id).strip()}.credentials.{site}"
    updates: dict[str, Any] = {
        f"{prefix}.method": "token" if token else "cookie",
        f"{prefix}.verified": True,
        f"{prefix}.verified_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        f"{prefix}.verified_method": "browser_login",
        f"{prefix}.cookie_name": DEFAULT_COOKIE_NAME,
    }
    if cookie_header:
        updates[f"{prefix}.cookie"] = cookie_header
    if token:
        updates[f"{prefix}.token"] = token
        if token_expires_at:
            updates[f"{prefix}.token_expires_at"] = int(token_expires_at)
    store.update(updates)


def _token_expiry(token: str | None) -> int | None:
    if not token:
        return None
    try:
        from .jwt_token import decode_jwt

        claims = decode_jwt(token)
    except Exception:  # noqa: BLE001 - an opaque token simply has no expiry
        return None
    return claims.expires_at if claims else None


async def login_and_save(
    site: str,
    user_id: str | int | None = None,
    *,
    config: AppConfig,
    secrets: Secrets,
    store: Any | None = None,
    headed: bool = True,
    page: Any | None = None,
    timeout_seconds: float | None = None,
    poll_seconds: float | None = None,
    session_root: Path | None = None,
) -> LoginOutcome:
    """Open this site's real login page, wait for the user, save his session."""
    from .sources.registry import create_source

    site = str(site or "").strip().lower()
    who = user_key(user_id)
    source = create_source(site, {}, config, secrets)
    try:
        auth_cfg = site_login_config(source)
        base_url = str(getattr(source, "base_url", "") or "")
        profile = source.site_profile
        timeout = float(
            timeout_seconds
            if timeout_seconds is not None
            else auth_cfg.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS
        )
        step(
            "site_config",
            site=site,
            user=who,
            base_url=safe_url(base_url),
            login_url=safe_url(str(auth_cfg.get("login_url") or "/login")),
            timeout_s=timeout,
            mode=str(auth_cfg.get("mode") or profile.auth.mode or "cookie"),
            logged_in_markers=len(auth_cfg.get("logged_in_markers") or []),
            logged_out_markers=len(auth_cfg.get("logged_out_markers") or []),
        )
        broker = LoginBroker(
            profile=profile,
            base_url=base_url,
            login_url=str(auth_cfg.get("login_url") or "/login"),
            settings=dict(getattr(source, "settings", {}) or {}),
            timeout_seconds=timeout,
            poll_seconds=float(poll_seconds if poll_seconds is not None else DEFAULT_POLL_SECONDS),
            headed=headed,
            user_id=who,
            session_root=session_root,
        )
        step(
            "broker_ready",
            site=site,
            user=who,
            login_url=safe_url(broker.login_target()),
            timeout_s=broker.timeout_seconds,
            poll_s=broker.poll_seconds,
            headed=broker.headed,
        )
        try:
            session = await broker.open_and_wait(page=page)
        except RuntimeError as exc:
            log.warning("[LOGIN] site=%s result=unavailable", site)
            lifecycle(
                "browser_unavailable",
                logging.WARNING,
                site=site,
                user=who,
                error=str(exc),
            )
            lifecycle("outcome", ok=False, site=site, user=who, reason="browser_unavailable")
            return LoginOutcome(
                site=site,
                user_id=who,
                ok=False,
                message="❌ بازکردن پنجرهٔ ورود ممکن نشد. کمی بعد دوباره تلاش کن.",
                auth_mode=broker.auth_mode,
            )
        except Exception as exc:  # noqa: BLE001 - recorded, then kept visible to the caller
            lifecycle(
                "error",
                logging.ERROR,
                site=site,
                user=who,
                stage="open_and_wait",
                error=safe_error(exc),
            )
            lifecycle("outcome", ok=False, site=site, user=who, reason="exception")
            raise

        if session is None:
            if broker.reason == "window_closed":
                message = (
                    "⏳ پنجره مرورگر قبل از تأیید ورود بسته شد و هیچ چیزی ذخیره نشد.\n"
                    "دوباره /market را بزن، وارد شو و پنجره را نبند؛ بعد از ورود چند ثانیه صبر کن تا خودم ببندم."
                )
            else:
                message = (
                    "⏳ زمان ورود تمام شد. مرورگر بسته شد و هیچ چیزی ذخیره نشد.\n"
                    "هر وقت خواستی دوباره تلاش کن."
                )
            lifecycle(
                "outcome",
                ok=False,
                site=site,
                user=who,
                reason=broker.reason,
                waited_s=broker.waited_seconds or timeout,
            )
            return LoginOutcome(
                site=site,
                user_id=who,
                ok=False,
                message=message,
                auth_mode=broker.auth_mode,
                waited_seconds=broker.waited_seconds or timeout,
            )

        if store is None:
            from .settings_store import get_store

            store = get_store()
        token = session.token or None
        _save_session(
            store,
            site,
            who,
            cookie_header=session.cookie_header,
            token=token,
            token_expires_at=_token_expiry(token),
        )
        lifecycle(
            "credentials_saved",
            site=site,
            user=who,
            method="token" if token else "cookie",
            has_cookie=bool(session.cookie_header),
            has_token=bool(token),
        )
        log.info(
            "[LOGIN] site=%s user=%s saved=%s mode=%s",
            site,
            who,
            Path(session.storage_path).name if session.storage_path else "",
            session.auth_mode,
        )
        lifecycle(
            "outcome",
            ok=True,
            site=site,
            user=who,
            reason="signed_in",
            waited_s=session.waited_seconds,
        )
        return LoginOutcome(
            site=site,
            user_id=who,
            ok=True,
            message=("✅ ورود ثبت شد.\nنشست فقط برای حساب خودت ذخیره شد؛ رمز یا کد ورود هرگز دیده نشد."),
            storage_path=session.storage_path,
            auth_mode=session.auth_mode,
            waited_seconds=session.waited_seconds,
        )
    finally:
        try:
            await source.aclose()
        except Exception:  # noqa: BLE001
            log.debug("[LOGIN] source close failed", exc_info=True)


__all__ = ["DEFAULT_USER_ID", "LoginOutcome", "login_and_save", "site_login_config"]
