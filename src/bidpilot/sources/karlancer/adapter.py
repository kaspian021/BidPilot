"""Karlancer (www.karlancer.com) source adapter.

The site is an Angular app with no session cookie: its login is a JWT in
``localStorage`` under ``auth-token``, sent as ``Authorization: Bearer <token>``.
Reading is public JSON (``/api/publics/projects/<code>``), so the list and the
detail come from the site's own API instead of scraping a rendered shell.

Submitting is deliberately a single, clearly named call
(:meth:`KarlancerSource._post_proposal`) that stays disabled until the real
request is confirmed: every bid costs «توکن» on this site, so guessing its
endpoint is not acceptable.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx

from ...models import Project, Proposal, SubmissionResult, SubmissionStatus
from ..html_market import HtmlMarketSource, load_yaml_settings
from ..registry import register_source
from .api import apply_project_data
from .profile import profile_for
from .slug import project_code

log = logging.getLogger(__name__)

_CONFIG_PATH = Path(__file__).with_name("config.yaml")

_DISABLED_MESSAGE = (
    "ثبت پیشنهاد در کارلنسر هنوز تأیید نشده است: هر پیشنهاد «توکن» خرج می‌کند و آدرس دقیق "
    "ارسال آن یک‌بار باید با یک درخواست واقعی تأیید شود. تا آن روز این سایت فقط برای "
    "خواندن و آماده‌سازی پیشنهاد فعال است."
)


def load_default_settings() -> dict[str, Any]:
    return load_yaml_settings(_CONFIG_PATH)


@register_source("karlancer")
class KarlancerSource(HtmlMarketSource):
    name = "karlancer"
    config_file = _CONFIG_PATH
    default_base_url = "https://www.karlancer.com"

    @property
    def site_profile(self):
        return profile_for(self.settings)

    # -------------------------------------------------------------------- api
    def api_root(self) -> str:
        configured = str((self.settings.get("api") or {}).get("base_url") or "").strip()
        return (configured or urljoin(self.base_url + "/", "/api")).rstrip("/")

    async def public_json(self, path: str) -> Any | None:
        """GET a public JSON endpoint (no login needed for reading)."""
        url = urljoin(self.api_root() + "/", str(path).lstrip("/"))
        try:
            client = await self.client()
            response = await client.get(url, headers={"accept": "application/json"})
        except httpx.HTTPError as exc:
            log.warning(
                "[MARKET][API] source=%s path=%s outcome=network_error error_type=%s",
                self.name,
                str(path).split("?", 1)[0],
                type(exc).__name__,
            )
            return None
        log.info(
            "[MARKET][API] source=%s path=%s status=%s",
            self.name,
            str(path).split("?", 1)[0],
            response.status_code,
        )
        if response.status_code != 200:
            return None
        try:
            return response.json()
        except ValueError:
            return None

    def _trusts_http_page(self) -> bool:
        """May a plain-HTTP project page prove "no tokens"? Only if the config says so."""
        detail = self.settings.get("detail") if isinstance(self.settings.get("detail"), dict) else {}
        return bool(detail.get("trust_http_page_no_tokens", False))

    # --------------------------------------------------------------- details
    async def _page_availability(self, project: Project) -> dict[str, Any]:
        """Can this project take a bid right now (including "no tokens")?"""
        url = project.url or urljoin(self.base_url + "/", f"projects/{project.external_id}")
        try:
            html = await self.get_html(url)
        except Exception as exc:  # noqa: BLE001 - a missing page is not a hard failure
            log.info(
                "[MARKET][PAGE] source=%s id=%s outcome=unavailable error_type=%s",
                self.name,
                project.external_id,
                type(exc).__name__,
            )
            return {"available": None, "state": "unknown", "reason": ""}
        state = self.site_profile.proposal_state(html, self.settings)
        if state.get("state") == "no_tokens" and not self._trusts_http_page():
            # Karlancer keeps the login in localStorage, so this plain HTTP page is the
            # GUEST view, and guests are always offered the "buy a proposal" buttons.
            # That is no evidence about THIS account's tokens: let the signed-in browser
            # decide at submit time instead of skipping every project for nothing.
            log.info(
                "[MARKET][PROPOSAL-STATE] source=%s id=%s state=no_tokens trusted=False "
                "reason=guest_http_page (decided later by the signed-in browser)",
                self.name,
                project.external_id,
            )
            return {"available": None, "state": "unknown", "reason": "", "has_trigger": False}
        log.info(
            "[MARKET][PROPOSAL-STATE] source=%s id=%s state=%s evidence=%r",
            self.name,
            project.external_id,
            state.get("state"),
            str(state.get("evidence") or "")[:80],
        )
        return state

    async def enrich_project(self, project: Project) -> Project:
        """Full detail from the public JSON API, plus this project's page state."""
        code = project_code(project.external_id) or project.external_id
        payload = await self.public_json(f"publics/projects/{code}?logged_in=1")
        enriched, _data = apply_project_data(project, payload, self.base_url, self.name)
        state = await self._page_availability(enriched)
        raw = dict(enriched.raw or {})
        raw["proposal_availability"] = state.get("state") or "unknown"
        raw["proposal_availability_reason"] = state.get("reason") or ""
        raw["proposal_has_trigger"] = bool(state.get("has_trigger"))
        enriched = enriched.model_copy(update={"raw": raw})
        return self._stamp_rules([enriched])[0]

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
                project.external_id,
            )
            return SubmissionResult(
                status=SubmissionStatus.SKIPPED,
                message=_DISABLED_MESSAGE,
                payload_debug={
                    "reason_code": "submit_not_confirmed",
                    "endpoint_confirmed": False,
                    "costs_credits": True,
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
        """The one place a Karlancer bid would be sent. Endpoint not confirmed yet."""
        log.warning(
            "[BID][SUBMIT] source=%s id=%s outcome=endpoint_unconfirmed",
            self.name,
            project.external_id,
        )
        return SubmissionResult(
            status=SubmissionStatus.FAILED,
            message=(
                "آدرس دقیق ارسال پیشنهاد کارلنسر هنوز تأیید نشده است؛ با live_submit=true "
                "هیچ درخواستی به سایت فرستاده نشد."
            ),
            payload_debug={
                "reason_code": "endpoint_unconfirmed",
                "request_sent": False,
                "amount": amount,
                "days": delivery_days,
            },
        )


__all__ = ["KarlancerSource", "load_default_settings"]
