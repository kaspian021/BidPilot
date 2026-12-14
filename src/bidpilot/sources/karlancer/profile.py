"""Everything Karlancer-specific, in the site's own package.

Measured on the live site (viewport about 1200px wide, logged in):

* the project page has the link «ثبت پیشنهاد روی پروژه», which opens a wizard;
* step 1 ends with «ادامه و ثبت پیشنهاد»;
* step 2 is the form: ``input[placeholder="تعداد روز"]``,
  ``input[placeholder="قیمت"]``, a textarea whose placeholder starts
  «به صورت کامل و دقیق روند انجام پروژه ...», «اضافه کردن مرحله جدید» and the
  final button «ارسال پیشنهاد»;
* each bid spends «توکن»; without tokens the page shows the purchase buttons
  «خرید پیشنهاد برنزی/نقره‌ای/طلایی» instead of the form.

The core never imports this module; it only calls the profile it is given.
"""

from __future__ import annotations

import re
from typing import Any

from bs4 import BeautifulSoup

from ..html_parser import clean_text
from ..site_api import AuthSpec, ProposalFormSpec, SiteProfile

TRIGGER_LABELS = (
    "ثبت پیشنهاد روی پروژه",
    "ثبت پیشنهاد روی این پروژه",
    "ثبت پیشنهاد",
    "ارسال پیشنهاد روی پروژه",
)
TRIGGER_DENY_LABELS = (
    "ثبت پروژه",
    "ایجاد پروژه",
    "پروژه جدید",
    "خرید پیشنهاد",
    "ادامه و ثبت پیشنهاد",
    "ارسال پیشنهاد",
    "پنل",
    "خروج",
)
TRIGGER_HREF_TERMS = ("proposal", "bid")
SUBMIT_LABELS = ("ارسال پیشنهاد",)
CANCEL_LABELS = ("انصراف", "بستن", "لغو")
MILESTONE_LABELS = ("اضافه کردن مرحله جدید", "مرحله جدید", "مرحله")
DIALOG_SELECTORS = (
    "[role='dialog']",
    "[role='alertdialog']",
    "dialog[open]",
    "mat-dialog-container",
    ".modal-dialog",
    ".modal.show",
    "[class*='dialog']",
    "[class*='modal']",
)

#: shown instead of the form when the account has no tokens for a bid
NO_CREDITS_MARKERS = (
    "خرید پیشنهاد برنزی",
    "خرید پیشنهاد نقره‌ای",
    "خرید پیشنهاد نقره‌ای",
    "خرید پیشنهاد طلایی",
    "خرید پیشنهاد",
)

_NO_CREDITS_REASON = "توکن کافی برای ثبت پیشنهاد نیست؛ صفحه به‌جای فرم، دکمه‌های خرید پیشنهاد را نشان داد."

FORM_SPEC = ProposalFormSpec(
    trigger_labels=TRIGGER_LABELS,
    trigger_deny_labels=TRIGGER_DENY_LABELS,
    trigger_href_terms=TRIGGER_HREF_TERMS,
    submit_labels=SUBMIT_LABELS,
    cancel_labels=CANCEL_LABELS,
    featured_labels=("پیشنهاد ویژه", "ویژه"),
    milestone_labels=MILESTONE_LABELS,
    amount_names=("price", "amount"),
    days_names=("days", "delivery_days"),
    description_names=("description", "proposal"),
    payment_prefixes=("payment",),
    dialog_selectors=DIALOG_SELECTORS,
    login_paths=("/login", "/auth/login"),
)

AUTH = AuthSpec(
    mode="bearer_local_storage",
    local_storage_key="auth-token",
    user_storage_key="user.data",
    token_header="Authorization",
    token_prefix="Bearer",
)

_NORMALISE = str.maketrans({"ي": "ی", "ك": "ک"})


def _normalise(value: str) -> str:
    text = clean_text(value or "").translate(_NORMALISE).replace("\u200c", " ")
    return re.sub(r"\s+", " ", text).strip().casefold()


def _labels(settings: dict[str, Any], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    value = settings.get(key)
    if not isinstance(value, list):
        return default
    cleaned = tuple(str(item) for item in value if str(item).strip())
    return cleaned or default


def form_spec(settings: dict[str, Any] | None = None) -> ProposalFormSpec:
    """The wizard controls: ``config.yaml`` first, measured defaults otherwise."""
    cfg = dict(settings or {})
    return ProposalFormSpec(
        trigger_labels=_labels(cfg, "trigger_labels", FORM_SPEC.trigger_labels),
        trigger_deny_labels=_labels(cfg, "trigger_deny_labels", FORM_SPEC.trigger_deny_labels),
        trigger_href_terms=_labels(cfg, "trigger_href_terms", FORM_SPEC.trigger_href_terms),
        submit_labels=_labels(cfg, "submit_labels", FORM_SPEC.submit_labels),
        cancel_labels=_labels(cfg, "cancel_labels", FORM_SPEC.cancel_labels),
        featured_labels=_labels(cfg, "featured_labels", FORM_SPEC.featured_labels),
        milestone_labels=_labels(cfg, "milestone_labels", FORM_SPEC.milestone_labels),
        amount_names=_labels(cfg, "amount_names", FORM_SPEC.amount_names),
        days_names=_labels(cfg, "days_names", FORM_SPEC.days_names),
        description_names=_labels(cfg, "description_names", FORM_SPEC.description_names),
        payment_prefixes=_labels(cfg, "payment_prefixes", FORM_SPEC.payment_prefixes),
        dialog_selectors=_labels(cfg, "dialog_selectors", FORM_SPEC.dialog_selectors),
        login_paths=_labels(cfg, "login_paths", FORM_SPEC.login_paths),
    )


def _visible_text(html: str) -> str:
    soup = BeautifulSoup(html or "", "lxml")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    return _normalise(soup.get_text(" ", strip=True))


def _no_credits_markers(settings: dict[str, Any] | None) -> tuple[str, ...]:
    cfg = dict(settings or {})
    for source in (
        cfg,
        cfg.get("bid") if isinstance(cfg.get("bid"), dict) else {},
        cfg.get("detail") if isinstance(cfg.get("detail"), dict) else {},
    ):
        value = source.get("no_credits_markers")
        if isinstance(value, list) and value:
            return tuple(str(item) for item in value if str(item).strip())
    return NO_CREDITS_MARKERS


class KarlancerProfile(SiteProfile):
    name = "karlancer"
    modal_submit = True
    auth = AUTH
    form = FORM_SPEC

    # -- list ------------------------------------------------------------
    def apply_list_rows(
        self,
        html: str,
        projects: list[Any],
        source_name: str,
        base_url: str,
    ) -> list[Any]:
        from .listing import projects_from_links

        if projects:
            return projects
        return projects_from_links(html, base_url, source_name)

    # -- proposal --------------------------------------------------------
    def proposal_state(self, html: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        """Open, no tokens, or unknown. Only explicit page evidence decides."""
        result: dict[str, Any] = {
            "available": None,
            "state": "unknown",
            "reason": "",
            "evidence": "",
            "has_trigger": False,
        }
        if not html:
            return result
        text = _visible_text(html)
        for marker in _no_credits_markers(settings):
            if _normalise(marker) and _normalise(marker) in text:
                return {
                    **result,
                    "available": False,
                    "state": "no_tokens",
                    "reason": _NO_CREDITS_REASON,
                    "evidence": marker,
                }
        has_trigger = any(_normalise(label) in text for label in self.form.trigger_labels)
        result["has_trigger"] = has_trigger
        if has_trigger:
            return {**result, "available": True, "state": "open"}
        return result

    def own_bid_ids(self, payload: Any) -> set[str]:
        from .api import own_bid_codes
        from .slug import project_code

        codes = own_bid_codes(payload)
        # The project id this bot uses is the slug; keep only the code both sides share.
        return {project_code(code) or code for code in codes if code}

    def proposal_trigger_label(self, html: str) -> str:
        text = _visible_text(html)
        for label in self.form.trigger_labels:
            if _normalise(label) in text:
                return label
        return ""


PROFILE = KarlancerProfile()


def profile_for(settings: dict | None = None) -> KarlancerProfile:
    cfg = dict(settings or {})
    bid_cfg = dict(cfg.get("bid") or {})
    profile = KarlancerProfile()
    profile.form = form_spec(dict(bid_cfg.get("proposal_form") or {}))
    auth_cfg = dict(cfg.get("auth") or {})
    if auth_cfg:
        profile.auth = AuthSpec(
            mode=str(auth_cfg.get("mode") or AUTH.mode),
            local_storage_key=str(auth_cfg.get("local_storage_key") or AUTH.local_storage_key),
            user_storage_key=str(auth_cfg.get("user_storage_key") or AUTH.user_storage_key),
            token_header=str(auth_cfg.get("token_header") or AUTH.token_header),
            token_prefix=str(auth_cfg.get("token_prefix") or AUTH.token_prefix),
        )
    return profile


__all__ = ["AUTH", "FORM_SPEC", "KarlancerProfile", "PROFILE", "form_spec", "profile_for"]
