"""ParsKoders source adapter.

All site knowledge lives in this package: ``config.yaml``, ``profile.py``,
``session.py``, ``listing.py``, ``detail.py``, ``proposal_form.py`` and
``text_rules.py``. The shared core only calls the profile.

The real proposal POST stays behind ``bid.live_submit`` (false by default):
the send endpoint is known, but its exact request shape is not confirmed yet.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import httpx

from ...config import AppConfig, Secrets
from ...credentials import parse_cookie_header
from ...models import Project, Proposal, SubmissionResult, SubmissionStatus
from ..html_market import HtmlMarketSource, load_yaml_settings
from ..registry import register_source
from . import listing
from .profile import profile_for

log = logging.getLogger(__name__)

_CONFIG_PATH = Path(__file__).with_name("config.yaml")

_DISABLED_MESSAGE = (
    "ثبت پیشنهاد در پارس‌کدرز هنوز تأیید نشده است: آدرس ارسال پیدا شده اما شکل دقیق "
    "درخواست یک‌بار باید با یک پیشنهاد واقعی تأیید شود. تا آن روز این سایت فقط برای "
    "خواندن و آماده‌سازی پیشنهاد فعال است."
)


def load_default_settings() -> dict[str, Any]:
    return load_yaml_settings(_CONFIG_PATH)


@register_source("parscoders")
class ParscodersSource(HtmlMarketSource):
    name = "parscoders"
    config_file = _CONFIG_PATH
    default_base_url = "https://parscoders.com"

    def __init__(
        self,
        settings: dict[str, Any],
        config: AppConfig,
        secrets: Secrets,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(settings, config, secrets, client)
        # legacy single-site configuration (PARSOCODERS_COOKIE / config cookie)
        cookie = self.secrets.parscoders_cookie or self.settings.get("cookie", "")
        self._session_cookies: dict[str, str] = parse_cookie_header(cookie)

    # ------------------------------------------------------------------ http
    def cookies(self) -> dict[str, str]:
        cookies = super().cookies()
        cookies.update(getattr(self, "_session_cookies", {}) or {})
        return cookies

    # ------------------------------------------------------------------ auth
    def credentials_present(self) -> bool:
        return bool(self._session_cookies) or super().credentials_present()

    @property
    def site_profile(self):
        return profile_for(self.settings)

    # ------------------------------------------------------------------ list
    async def fetch_projects(self) -> list[Project]:
        """The RSS feed first when it is enabled, then the normal HTML list."""
        list_cfg = dict(self.settings.get("list") or {})
        if listing.rss_is_enabled(list_cfg):
            try:
                xml_text = await self.get_html(str(list_cfg["rss_url"]))
            except Exception as exc:  # noqa: BLE001 - the HTML list is the fallback
                log.warning(
                    "[MARKET][RSS] source=%s outcome=failed error_type=%s",
                    self.name,
                    type(exc).__name__,
                )
            else:
                projects = listing.parse_rss(xml_text, self.name, self.base_url)
                log.info("[MARKET][RSS] source=%s projects=%s", self.name, len(projects))
                if projects:
                    return projects
        return await super().fetch_projects()

    # --------------------------------------------------------------- bidding
    def live_submit_enabled(self) -> bool:
        return (self.settings.get("bid") or {}).get("live_submit") is True

    async def submit_bid(
        self,
        project: Project,
        proposal: Proposal,
        amount: int,
        delivery_days: int | None,
    ) -> SubmissionResult:
        """Refuse by default; one explicit flag enables the single real call."""
        if not self.live_submit_enabled():
            log.info(
                "[BID][DISABLED] source=%s id=%s reason=submit_not_confirmed",
                self.name,
                getattr(project, "external_id", ""),
            )
            return SubmissionResult(
                status=SubmissionStatus.SKIPPED,
                message=_DISABLED_MESSAGE,
                payload_debug={
                    "reason_code": "submit_not_confirmed",
                    "endpoint_confirmed": False,
                },
            )
        return await self._post_proposal(project, proposal, amount, delivery_days)

    async def _post_proposal(
        self,
        project: Project,
        proposal: Proposal,
        amount: int,
        delivery_days: int | None,
    ) -> SubmissionResult:
        """The one place a ParsKoders bid is sent (shared form/browser flow)."""
        return await super().submit_bid(project, proposal, amount, delivery_days)


__all__ = ["ParscodersSource", "load_default_settings", "parse_cookie_header"]
