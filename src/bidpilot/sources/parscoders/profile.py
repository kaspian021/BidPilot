"""Everything ParsKoders-specific, in the site's own package.

Measured on the live site (signed in as the user's own account):

* classic cookie login (``PHPSESSID`` + ``REMEMBERME``), no localStorage token;
* the header shows the account name and a «داشبورد» link when signed in;
* the proposal form is already in the page, inside the offcanvas
  ``.js-bid-send-parent`` (``form#init_message_form``);
* after a bid exists the page renders ``#bid_sent_card_custom`` with the
  amount, deadline, validity and status.

The core imports none of this; it only calls the profile it is given.
"""

from __future__ import annotations

from typing import Any

from ..site_api import AuthSpec, ProposalTextRules, SiteProfile
from . import detail, listing, proposal_form, session, text_rules
from .proposal_form import FORM_SPEC

AUTH = AuthSpec(mode="cookie", token_header="Authorization", token_prefix="Bearer")


class ParsKodersProfile(SiteProfile):
    name = "parscoders"
    #: the form lives in an offcanvas, so the trigger has to be opened first
    modal_submit = True
    auth = AUTH
    form = FORM_SPEC
    text = text_rules.TEXT_RULES

    # -- list/title ------------------------------------------------------
    def apply_list_rows(
        self,
        html: str,
        projects: list[Any],
        source_name: str,
        base_url: str,
    ) -> list[Any]:
        return listing.normalise_rows(projects, base_url)

    def clean_title(self, title: str) -> str:
        return detail.clean_title(title)

    def detail_title(self, html: str) -> str:
        return detail.page_title(html)

    # -- session ---------------------------------------------------------
    def session_state(self, html: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        return session.session_state(html, settings)

    # -- proposal --------------------------------------------------------
    def proposal_state(self, html: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        return proposal_form.proposal_availability(html, settings)

    def proposal_trigger_label(self, html: str) -> str:
        return proposal_form.trigger_label(html)

    def proposal_text_issues(self, text: str) -> list[str]:
        issue = text_rules.contact_issue(text)
        return [issue] if issue else []

    def proposal_rules(self) -> dict[str, Any]:
        rules = super().proposal_rules()
        rules["strip"] = list(text_rules.STRIP_PATTERNS)
        return rules


PROFILE = ParsKodersProfile()


def profile_for(settings: dict | None = None) -> ParsKodersProfile:
    """This site's profile, with the form controls taken from ``config.yaml``."""
    cfg = dict(settings or {})
    bid_cfg = dict(cfg.get("bid") or {})
    profile = ParsKodersProfile()
    profile.form = proposal_form.form_spec(dict(bid_cfg.get("proposal_form") or {}))
    return profile


#: the config-driven text rules (tests and docs)
DEFAULT_TEXT_RULES: ProposalTextRules = text_rules.TEXT_RULES

__all__ = ["AUTH", "DEFAULT_TEXT_RULES", "PROFILE", "ParsKodersProfile", "profile_for"]
