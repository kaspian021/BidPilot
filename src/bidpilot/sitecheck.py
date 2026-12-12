"""“Did the login actually work?” — one place both the bot and the CLI use.

After the account is stored we no longer guess: the source is built exactly the
way the scheduler builds it, the session is verified against the real site and
the listing is parsed once. The bot then tells the user «وارد حساب شما شدیم ✅»
before offering the start button.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .config import AppConfig, Secrets, load_config, secrets_from_store
from .credentials import mark_credentials_verified, site_credentials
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
    #: machine-readable cause of a failure, also written to the log (never a secret)
    reason_code: str = ""

    @property
    def title(self) -> str:
        if self.ok:
            head = "✅ وارد حساب شما شدیم"
        elif self.session_ok:
            head = "⚠️ ورود تأیید شد، اما لیست پروژه‌ها خوانده نشد"
        else:
            head = "❌ ورود به حساب انجام نشد"
        return f"{head} — {self.label}"

    def message(self) -> str:
        from html import escape

        lines = [f"<b>{escape(self.title)}</b>", escape(self.detail)]
        if self.ok and self.projects:
            lines.append(f"📋 {self.projects} پروژه در صفحه‌ی اول خوانده شد.")
        if not self.ok and self.session_ok:
            lines.append("")
            lines.append("حساب شما درست متصل است؛ مشکل از خواندن لیست پروژه‌های این سایت است، نه از ورود.")
        elif not self.ok:
            lines.append("")
            lines.append(
                f"🔑 /market → اتصال حساب «{escape(self.label)}» را بررسی یا دوباره انجام بده؛ "
                "اطلاعات ورود سایت دیگری را وارد نکن."
            )
        if not self.ok and self.reason_code:
            lines.append(f"🧾 کد بررسی: <code>{escape(self.reason_code)}</code>")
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
        projects = 0
        if ok and fetch_projects:
            try:
                health_ok, health_detail = await source.healthcheck()
                if health_ok:
                    # only the count line below is shown — appending the raw
                    # healthcheck text used to print the same sentence twice
                    projects = _project_count_from_detail(health_detail)
                else:
                    ok, detail = False, f"{detail}\n⚠️ {health_detail}"
                    reason_code = "session_ok_listing_unreadable"
            except Exception as exc:  # network hiccup on the listing page
                ok, detail = False, f"{detail}\n⚠️ لیست پروژه‌ها خوانده نشد: {exc}"
                reason_code = f"session_ok_listing_error_{type(exc).__name__}"
        result = SiteCheck(
            name,
            label,
            bool(ok),
            detail,
            method=creds.method,
            projects=projects,
            session_ok=session_ok,
            reason_code="" if ok else reason_code,
        )
        _check_event(
            "site_check_completed",
            logging.INFO if result.ok else logging.WARNING,
            name,
            ok=result.ok,
            session_ok=session_ok,
            reason_code=reason_code,
            method=creds.method,
            projects=projects,
        )
        if result.ok and name != "mock" and creds.method != "none":
            # a proven login is remembered (credential stays encrypted at
            # rest): starting the bot again never asks for it a second time
            try:
                mark_credentials_verified(store, name, chat_id=chat_id, method=creds.method)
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
