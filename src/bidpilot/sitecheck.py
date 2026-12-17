"""“Did the login actually work?” — one place both the bot and the CLI use.

After the account is stored we no longer guess: the source is built exactly the
way the scheduler builds it, the session is verified against the real site and
the listing is parsed once. API-token acceptance and web-session evidence are
reported separately when a marketplace exposes both.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .config import AppConfig, Secrets, load_config, secrets_from_store
from .credentials import invalidate_credentials_verification, mark_credentials_verified, site_credentials
from .onboarding import DEFAULT_SITE, site_label
from .settings_store import SettingsStore
from .sources import create_source

log = logging.getLogger(__name__)


@dataclass
class SiteCheck:
    site: str
    label: str
    ok: bool
    detail: str
    method: str = "cookie"
    projects: int = 0
    #: True when the account itself was accepted (even if the listing step then failed)
    session_ok: bool = False
    #: A marketplace API accepted the token; this does not prove web-session state.
    api_session_ok: bool = False
    #: machine-readable cause of a failure, also written to the log (never a secret)
    reason_code: str = ""
    #: the project list actually read for this check (never the dashboard)
    list_url: str = ""
    list_status: int = 0
    list_user_id: int | None = None
    list_user_id_source: str = ""
    #: why the list check passed or failed (machine-readable, secret-free)
    list_reason_code: str = ""
    web_session_state: str = ""

    @property
    def title(self) -> str:
        if not self.session_ok:
            head = "⚠️ اتصال حساب کامل تأیید نشد"
        elif self.ok:
            head = "✅ وارد حساب شما شدیم"
        elif self.session_ok:
            head = "⚠️ ورود تأیید شد، اما لیست پروژه‌ها خوانده نشد"
        else:
            head = "❌ ورود به حساب انجام نشد"
        return f"{head} — {self.label}"

    def message(self) -> str:
        from html import escape

        if not self.session_ok:
            return (
                f"<b>⚠️ اتصال حساب {escape(self.label)} کامل تأیید نشد</b>\n"
                f"از /market حساب «{escape(self.label)}» را دوباره متصل کن و بعد /test را بزن."
            )

        if not self.ok:
            return (
                f"<b>✅ اتصال حساب {escape(self.label)} برقرار است</b>\n"
                "دریافت پروژه‌ها فعلاً ممکن نشد. کمی بعد دوباره /test را اجرا کن."
            )

        lines = [f"<b>{escape(self.title)}</b>"]
        if self.projects:
            lines.append(f"📋 {self.projects} پروژه در صفحه‌ی اول خوانده شد.")
        return "\n".join(lines)


def _site_env(store: SettingsStore, config_path: str) -> tuple[AppConfig, Secrets]:
    cfg = load_config(config_path, store=store)
    secrets = secrets_from_store(Secrets(), store)
    return cfg, secrets


def _source_settings(cfg: AppConfig, site: str) -> dict[str, Any]:
    entry = cfg.source(site)
    return dict((entry.settings if entry else {}) or {})


async def check_site(
    store: SettingsStore,
    *,
    config_path: str = "config/config.yaml",
    site: str | None = None,
    fetch_projects: bool = True,
    chat_id: str | int | None = None,
    browser_proven: bool = False,
) -> SiteCheck:
    """Verify the active (or given) marketplace account, without sending anything.

    With ``chat_id`` the *user's own* account for that site is checked (never the
    machine-wide one that belongs to the operator).

    ``browser_proven`` is True only right after the login wizard's own browser saw
    the login succeed; it lets sites whose HTML has no text markers (client-rendered
    pages) be accepted by comparing the page with and without the cookie.
    """
    from .per_user import user_scope

    cfg, secrets = _site_env(store, config_path)
    if chat_id is not None:
        from .per_user import enforce_user_llm

        secrets = enforce_user_llm(cfg, secrets, store, chat_id)
    chosen = site
    if not chosen and chat_id is not None:
        try:
            from .per_user import get_user

            chosen = get_user(store, chat_id, "marketplace.name")
            if not chosen:
                names = get_user(store, chat_id, "marketplace.names")
                if isinstance(names, (list, tuple)) and names:
                    chosen = str(names[0])
        except Exception:  # noqa: BLE001
            chosen = None
    name = str(chosen or store.get("marketplace.name") or DEFAULT_SITE).strip().lower()
    label = site_label(name)
    source_settings = _source_settings(cfg, name)
    auth_mode = str((source_settings.get("auth") or {}).get("mode") or "cookie").strip().lower()
    creds = (
        site_credentials(name, store, chat_id=chat_id, method_default=auth_mode)
        if chat_id is not None
        else site_credentials(name, store, method_default=auth_mode)
    )

    try:
        with user_scope(chat_id):
            source = create_source(name, source_settings, cfg, secrets)
    except Exception as exc:  # unknown source / broken config
        return SiteCheck(name, label, False, f"سایت ساخته نشد: {exc}", method=creds.method)

    try:
        if name == "mock":
            ok, detail = await source.healthcheck()
            return SiteCheck(name, label, bool(ok), detail, method="none")

        if not creds.ready:
            return SiteCheck(
                name,
                label,
                False,
                "کوکی/نام کاربری ثبت نشده است — «/market» را بزن.",
                method=creds.method,
            )

        if hasattr(source, "allow_differential_proof"):
            source.allow_differential_proof = bool(browser_proven or creds.verified)
        _check_event(
            "site_check_started",
            logging.INFO,
            name,
            method=creds.method,
            browser_proven=bool(browser_proven),
            fetch_projects=bool(fetch_projects),
        )
        ok, detail = await source.verify_session()
        session_ok = bool(ok)
        verify_report = dict(getattr(source, "last_verify_report", {}) or {})
        reason_code = str(verify_report.get("reason_code") or ("session_ok" if ok else "session_rejected"))
        api_session_ok = bool(verify_report.get("api_session_ok")) or bool(
            ok and reason_code == "token_accepted_by_api"
        )
        require_web_session = bool(
            getattr(getattr(source, "site_profile", None), "require_web_session_for_api_token", False)
        )
        projects = 0
        listing_url = ""
        listing_status = 0
        listing_user_id: int | None = None
        listing_user_id_source = ""
        listing_reason = ""
        listing_web_state = ""
        listing_web_evidence = ""
        if fetch_projects:
            # Readability is decided only by the source's own list URL. The
            # account page (`/dashboard`) answers the login question alone: on
            # a client-rendered site it is an empty shell with no project cards.
            listing = await _listing_report(source)
            if listing is not None:
                listing_url = str(getattr(listing, "url", "") or "")
                listing_status = int(getattr(listing, "status", 0) or 0)
                listing_user_id = getattr(listing, "user_id", None)
                listing_user_id_source = str(getattr(listing, "user_id_source", "") or "")
                listing_reason = str(getattr(listing, "reason_code", "") or "")
                listing_web_state = str(getattr(listing, "web_session_state", "") or "")
                listing_web_evidence = str(getattr(listing, "web_session_evidence", "") or "")
                if require_web_session and listing_web_state == "logged_out":
                    session_ok = False
                    ok = False
                    reason_code = "web_session_guest"
                    api_detail = "توکن API معتبر است، اما " if api_session_ok else ""
                    detail = (
                        f"{api_detail}صفحه‌ی وب پونیشا با نشانه‌های ورود/ثبت‌نامِ مهمان نمایش داده شد "
                        f"({listing_web_evidence or 'guest_header'}). فهرست پروژه‌ها ممکن است عمومی باشد؛ "
                        "برای ارسال پیشنهاد باید نشست وب را از /market تازه کنی."
                    )
                elif require_web_session and listing_web_state == "logged_in":
                    session_ok = True
                    ok = True
                    if not api_session_ok:
                        detail = f"{detail}\nنشانه‌های حساب واردشده در صفحه‌ی پروژه‌ها تأیید شد."
                elif require_web_session and api_session_ok:
                    session_ok = False
                    ok = False
                    reason_code = "web_session_unproven"
                    detail = (
                        "توکن API پونیشا معتبر است، اما نشانه‌ی قطعی نشست وب در صفحه‌ی پروژه‌ها پیدا نشد. "
                        "فهرست پروژه‌ها ممکن است عمومی باشد؛ برای تأیید ورود و ارسال پیشنهاد، نشست را از /market تازه کن."
                    )
                if listing.ok:
                    projects = int(getattr(listing, "projects", 0) or 0)
                    if not session_ok and reason_code not in {"web_session_guest", "web_session_unproven"}:
                        # A readable project list is enough to run; the empty
                        # account shell is not a reason to send the user back.
                        ok = True
                        detail = (
                            f"{detail}\n✅ صفحه‌ی لیست پروژه‌ها خوانده شد "
                            "(صفحه‌ی حساب پوسته‌ی خالی بود، ولی لیست سالم است)."
                        )
                else:
                    ok = False
                    detail = f"{detail}\n⚠️ {listing.detail}"
                    if reason_code not in {"web_session_guest", "web_session_unproven"}:
                        reason_code = (
                            "session_ok_listing_unreadable" if session_ok else (listing_reason or reason_code)
                        )
        elif require_web_session and api_session_ok:
            session_ok = False
            ok = False
            reason_code = "web_session_unproven"
            detail = (
                "توکن API پونیشا معتبر است، اما نشست وب بررسی نشد؛ "
                "برای تأیید ورود و ارسال پیشنهاد، «/test» را با بررسی فهرست اجرا کن."
            )
        result = SiteCheck(
            name,
            label,
            bool(ok),
            detail,
            method=creds.method,
            projects=projects,
            session_ok=session_ok,
            api_session_ok=api_session_ok,
            reason_code="" if ok else reason_code,
            list_url=listing_url,
            list_status=listing_status,
            list_user_id=listing_user_id,
            list_user_id_source=listing_user_id_source,
            list_reason_code=listing_reason,
            web_session_state=listing_web_state,
        )
        if (
            require_web_session
            and not session_ok
            and reason_code
            in {
                "web_session_guest",
                "web_session_unproven",
            }
        ):
            try:
                invalidate_credentials_verification(store, name, chat_id=chat_id)
            except Exception:
                log.exception("Could not invalidate unproven web session site=%s", name)
        _check_event(
            "site_check_completed",
            logging.INFO if result.ok else logging.WARNING,
            name,
            ok=result.ok,
            session_ok=session_ok,
            api_session_ok=api_session_ok,
            web_session_state=listing_web_state,
            web_session_evidence=listing_web_evidence,
            reason_code=reason_code,
            method=creds.method,
            projects=projects,
            list_url=_public_list_url(listing_url),
            list_status=listing_status,
            list_reason_code=listing_reason,
            user_id=listing_user_id,
            user_id_source=listing_user_id_source,
        )
        if result.ok and session_ok and name != "mock" and creds.method != "none":
            # a proven login is remembered (credential stays encrypted at
            # rest): starting the bot again never asks for it a second time
            try:
                mark_credentials_verified(
                    store,
                    name,
                    chat_id=chat_id,
                    method="web_session" if require_web_session else creds.method,
                )
            except Exception:  # noqa: BLE001 - bookkeeping must not fail the check
                pass
        return result
    finally:
        try:
            await source.aclose()
        except Exception:  # pragma: no cover
            pass


def _check_event(event: str, level: int, site: str, **fields: Any) -> None:
    """Structured, secret-free log line for every stage of a site check."""
    try:
        from . import obs

        obs.event(event, level, site=site, **fields)
    except Exception:  # noqa: BLE001 - diagnostics must never change the result
        pass


async def _listing_report(source: Any) -> Any:
    """The source's own listing verdict, with a healthcheck fallback for old sources."""
    checker = getattr(source, "check_listing", None)
    if callable(checker):
        try:
            return await checker()
        except Exception as exc:  # noqa: BLE001 - a crash is a failed check, not a traceback
            return _SimpleListing(False, f"لیست پروژه‌ها خوانده نشد: {exc}", reason="listing_error")
    try:
        ok, detail = await source.healthcheck()
    except Exception as exc:  # noqa: BLE001
        return _SimpleListing(False, f"لیست پروژه‌ها خوانده نشد: {exc}", reason="listing_error")
    return _SimpleListing(
        bool(ok),
        detail,
        projects=_project_count_from_detail(detail),
        reason="listing_ok" if ok else "listing_unreadable",
    )


class _SimpleListing:
    """Minimal listing result for sources that only expose ``healthcheck``,"""

    def __init__(
        self,
        ok: bool,
        detail: str,
        *,
        projects: int = 0,
        reason: str = "",
    ) -> None:
        self.ok = ok
        self.detail = detail
        self.projects = projects
        self.url = ""
        self.status = 0
        self.user_id = None
        self.user_id_source = ""
        self.reason_code = reason


_SECRET_PARAM = re.compile(r"(token|key|auth|session|secret|password|signature|cookie)", re.IGNORECASE)


def _public_list_url(url: str) -> str:
    """The list URL for logs: keeps the profile id, drops secret-like parameters."""
    try:
        parsed = urlsplit(str(url or ""))
    except ValueError:
        return ""
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not _SECRET_PARAM.search(key)
    ]
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), ""))


def _project_count_from_detail(detail: str) -> int:
    text = str(detail or "")
    for token in text.replace("،", " ").split():
        cleaned = token.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789"))
        if cleaned.isdigit():
            return int(cleaned)
    return 0


def quick_status(store: SettingsStore) -> str:
    """Cheap, offline snapshot for /status (no network)."""
    site = str(store.get("marketplace.name") or DEFAULT_SITE)
    creds = site_credentials(site, store)
    return f"{site_label(site)} — {creds.summary}"


__all__ = ["SiteCheck", "check_site", "quick_status"]
