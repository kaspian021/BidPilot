"""One small, explicit interface for every marketplace site.

The core never knows how a site opens its proposal form, which labels its
buttons carry, or which text its rules ban. It asks the site object. Adding a
marketplace therefore means one new package under ``sources/<name>/`` with an
adapter and a config file — no change in a shared module.

A site profile supplies everything that is specific to the site:

* ``form`` — labels and field names of the proposal form;
* ``text`` — extra prompt rules and banned/stripped text patterns;
* hooks for embedded page data, list rows, own bids, title/description cleaning;
* ``proposal_state()`` — can this project still take a proposal?

``SiteProfile`` is the generic default: every hook is a safe no-op, so a site
that needs nothing special just does not override it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ProposalFormSpec:
    """Every control the browser flow needs, named by the site itself."""

    #: visible labels of the control that opens the form (never the submit one)
    trigger_labels: tuple[str, ...] = ()
    #: labels that are never a trigger (employer «post a project» etc.)
    trigger_deny_labels: tuple[str, ...] = ()
    #: href/text terms for a fallback trigger link
    trigger_href_terms: tuple[str, ...] = ()
    submit_labels: tuple[str, ...] = ()
    cancel_labels: tuple[str, ...] = ()
    featured_labels: tuple[str, ...] = ()
    milestone_labels: tuple[str, ...] = ()
    #: measured ``name`` values; tried before any heuristic
    amount_names: tuple[str, ...] = ()
    days_names: tuple[str, ...] = ()
    description_names: tuple[str, ...] = ()
    #: ``name`` prefixes of extra controls to read but not fill (e.g. payments)
    payment_prefixes: tuple[str, ...] = ()
    #: CSS selectors of the container the trigger opens (a client-rendered dialog)
    dialog_selectors: tuple[str, ...] = ()
    #: URL path fragments that mean "you must log in"
    login_paths: tuple[str, ...] = ("/login", "/signin")

    def as_dict(self) -> dict[str, Any]:
        return {
            "trigger_labels": list(self.trigger_labels),
            "trigger_deny_labels": list(self.trigger_deny_labels),
            "trigger_href_terms": list(self.trigger_href_terms),
            "submit_labels": list(self.submit_labels),
            "cancel_labels": list(self.cancel_labels),
            "featured_labels": list(self.featured_labels),
            "milestone_labels": list(self.milestone_labels),
            "amount_names": list(self.amount_names),
            "days_names": list(self.days_names),
            "description_names": list(self.description_names),
            "payment_prefixes": list(self.payment_prefixes),
            "dialog_selectors": list(self.dialog_selectors),
            "login_paths": list(self.login_paths),
        }


@dataclass(frozen=True)
class AuthSpec:
    """How one site proves a login. Generic: every site picks one strategy.

    ``cookie`` is the old behaviour (a session cookie the user pasted).
    ``bearer_local_storage`` is for sites whose login is only a token their own
    JavaScript keeps in ``localStorage`` (for example an Angular app with no
    session cookie): the user logs in once in a real browser and the token is
    read from the key below.
    """

    #: cookie | credentials | bearer_local_storage | none
    mode: str = "cookie"
    #: localStorage key that holds the token (bearer_local_storage only)
    local_storage_key: str = ""
    #: localStorage key that holds the user object (never a secret)
    user_storage_key: str = ""
    #: header the site expects the token in
    token_header: str = "Authorization"
    #: text in front of the token in that header
    token_prefix: str = "Bearer"

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "local_storage_key": self.local_storage_key,
            "user_storage_key": self.user_storage_key,
            "token_header": self.token_header,
            "token_prefix": self.token_prefix,
        }


@dataclass(frozen=True)
class ProposalTextRules:
    """Extra rules the site adds to the generated proposal text."""

    #: lines appended to the system prompt for this site
    prompt_rules: str = ""
    #: ``(name, regex)`` patterns that must never reach the form
    banned: tuple[tuple[str, str], ...] = ()
    #: regexes removed from the generated text before validation
    strip: tuple[str, ...] = ()
    #: the text is retried (once) when it is shorter than this
    min_answer_chars: int = 0


class SiteProfile:
    """The generic site: no selectors, no labels, no site strings.

    Plain class attributes on purpose: a subclass sets ``form``/``text``/``name``
    as class attributes, and nothing overwrites them at construction time.
    """

    name: str = "generic"
    #: True when the proposal form exists only after a click (a modal)
    modal_submit: bool = False
    #: True when this site's API token must not be sent to its HTML origin.
    api_token_only: bool = False
    #: True when a valid API token is insufficient proof of the web session.
    require_web_session_for_api_token: bool = False
    #: how a login is proved on this site
    auth: AuthSpec = AuthSpec()
    form: ProposalFormSpec = ProposalFormSpec()
    text: ProposalTextRules = ProposalTextRules()

    def auth_dict(self) -> dict[str, Any]:
        return self.auth.as_dict()

    # -- page/title/description hooks -----------------------------------
    def clean_title(self, title: str) -> str:
        return title

    def detail_title(self, html: str) -> str:
        """The project name from a detail page (empty = keep the list title)."""
        return ""

    def clean_description(self, text: str) -> str:
        return text

    # -- list/detail hooks ----------------------------------------------
    def list_rows(self, html: str) -> list[dict[str, Any]]:
        """Project rows from embedded page data (empty = parse the HTML)."""
        return []

    def apply_list_rows(
        self,
        html: str,
        projects: list[Any],
        source_name: str,
        base_url: str,
    ) -> list[Any]:
        """Merge embedded rows into the parsed projects (default: unchanged)."""
        return projects

    def embedded_budget(self, html: str, external_id: str | None) -> Any | None:
        """Budget from embedded page data, or None."""
        return None

    def account_id_from_page(self, html: str) -> int | None:
        """Account id from a logged-in page (None = not supported)."""
        return None

    def own_bid_ids(self, payload: Any) -> set[str]:
        """Project ids already bid on, from the site's own JSON reply."""
        return set()

    # -- session hooks ---------------------------------------------------
    def session_state(self, html: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        """Is this page the signed-in view?

        Returns ``{"state": "logged_in" | "logged_out" | "unknown",
        "evidence": "<what decided it>"}``. Unknown by default: a site that
        cannot tell keeps the old behaviour.
        """
        return {"state": "unknown", "evidence": ""}

    # -- proposal hooks --------------------------------------------------
    def proposal_state(self, html: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        """Is the project still open? Unknown by default."""
        return {
            "available": None,
            "state": "unknown",
            "reason": "",
            "evidence": "",
            "has_trigger": False,
        }

    def proposal_text_issues(self, text: str) -> list[str]:
        """Extra refusals for one proposal text (empty = fine).

        The generic implementation applies the site's own banned patterns, so a
        site only lists them once in ``ProposalTextRules.banned``.
        """
        import re

        for name, pattern in self.text.banned:
            try:
                found = re.search(str(pattern), str(text or ""), re.IGNORECASE)
            except re.error:
                continue
            if found:
                return [f"متن پیشنهاد اطلاعات تماس دارد ({name})؛ سایت این را ممنوع کرده و ریسک بن دارد."]
        return []

    def proposal_rules(self) -> dict[str, Any]:
        """The text rules as data, so the core can apply them generically."""
        return {
            "prompt_rules": self.text.prompt_rules,
            "banned": [[name, pattern] for name, pattern in self.text.banned],
            "strip": list(self.text.strip),
            "min_answer_chars": int(self.text.min_answer_chars or 0),
        }

    def form_dict(self) -> dict[str, Any]:
        return self.form.as_dict()


__all__ = ["AuthSpec", "ProposalFormSpec", "ProposalTextRules", "SiteProfile"]
