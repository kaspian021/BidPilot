"""The Ponisha implementation of :class:`~bidpilot.sources.site_api.SiteProfile`.

This module is the single binding point between the shared core and everything
Ponisha-specific: the embedded Next.js data, the modal proposal form, the
title/description shapes and the proposal text rules. The core imports none of
it; it only calls the profile it is given.
"""

from __future__ import annotations

from typing import Any

from ..site_api import ProposalTextRules, SiteProfile
from . import next_data, proposal_page, session, text_rules
from .proposal_page import FORM_SPEC


class PonishaProfile(SiteProfile):
    name = "ponisha"
    modal_submit = True
    api_token_only = True
    require_web_session_for_api_token = True
    form = FORM_SPEC
    text = text_rules.TEXT_RULES

    # -- page/title/description -----------------------------------------
    def clean_title(self, title: str) -> str:
        return text_rules.clean_project_title(title)

    def clean_description(self, text: str) -> str:
        return text_rules.cut_related_projects(text)

    # -- list/detail -----------------------------------------------------
    def list_rows(self, html: str) -> list[dict[str, Any]]:
        return next_data.next_data_search_items(html)

    def apply_list_rows(
        self,
        html: str,
        projects: list[Any],
        source_name: str,
        base_url: str,
    ) -> list[Any]:
        items = self.list_rows(html)
        if not items:
            return projects
        by_id = {str(item.get("id")): item for item in items if item.get("id") is not None}
        for project in projects:
            item = by_id.get(str(project.external_id))
            if item is not None:
                next_data.apply_list_item(project, item, source_name)
        if projects:
            return projects
        built: list[Any] = []
        seen: set[str] = set()
        for item in items:
            project = next_data.project_from_list_item(item, source_name, base_url)
            if project is None or project.uid in seen:
                continue
            seen.add(project.uid)
            built.append(project)
        return built

    def embedded_budget(self, html: str, external_id: str | None) -> Any | None:
        return next_data.next_data_budget(html, external_id)

    def account_id_from_page(self, html: str) -> int | None:
        return next_data.user_id_from_html(html)

    def own_bid_ids(self, payload: Any) -> set[str]:
        return next_data.already_bid_project_ids(payload)

    def parse_list(
        self,
        html: str,
        settings: dict[str, Any],
        source_name: str,
        base_url: str,
    ) -> list[Any]:
        """Parse the list page with the core parser, then merge the site rows."""
        from ..html_parser import parse_list_page

        projects = parse_list_page(html, settings, source_name, base_url)
        return self.apply_list_rows(html, projects, source_name, base_url)

    def enrich_detail(self, html: str, project: Any, settings: dict[str, Any]) -> Any:
        """Detail enrichment with this site's hooks (budget, title, availability)."""
        from ..html_parser import enrich_from_detail

        return enrich_from_detail(
            html,
            project,
            settings,
            embedded_budget=self.embedded_budget,
            title_cleaner=self.clean_title,
            description_cleaner=self.clean_description,
            proposal_state=self.proposal_state,
        )

    # -- session ---------------------------------------------------------
    def session_state(self, html: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        return session.session_state(html, settings)

    # -- proposal --------------------------------------------------------
    def proposal_state(self, html: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        return proposal_page.proposal_availability(html, settings)

    def proposal_trigger_label(self, html: str) -> str:
        return proposal_page.proposal_trigger_label(html)

    def proposal_text_issues(self, text: str) -> list[str]:
        issue = text_rules.contact_issue(text)
        return [issue] if issue else []

    def proposal_rules(self) -> dict[str, Any]:
        rules = super().proposal_rules()
        rules["strip"] = list(text_rules.STRIP_PATTERNS)
        return rules


PROFILE = PonishaProfile()


def profile_for(settings: dict | None = None) -> PonishaProfile:
    """This site's profile, with the form controls taken from ``config.yaml``."""
    cfg = dict(settings or {})
    bid_cfg = dict(cfg.get("bid") or {})
    profile = PonishaProfile()
    profile.form = proposal_page.form_spec(dict(bid_cfg.get("proposal_form") or {}))
    return profile


#: kept as a name for the config-driven default rules (tests and docs)
DEFAULT_TEXT_RULES: ProposalTextRules = text_rules.TEXT_RULES

__all__ = ["DEFAULT_TEXT_RULES", "PROFILE", "PonishaProfile", "profile_for"]
