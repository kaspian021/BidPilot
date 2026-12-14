"""ParsKoders' proposal form, as measured on a signed-in page.

The form is already in the HTML, inside the offcanvas ``.js-bid-send-parent``:
``form#init_message_form`` (``name="init_message"``, class ``needs-validation``).
The «ارسال پیشنهاد» button opens that offcanvas; the user does not navigate.

Measured fields: ``_token`` (hidden CSRF, fresh on each page load),
``bidAmount`` (Toman, ``data-toman=1``), ``deadline`` (days),
``initEscrowPercent``, ``expertGuaranteePercent``, ``validDays``, ``message``
(textarea, placeholder «توضیحات»), ``files[]``.

Submit: ``#msg_submit_btn`` («ارسال پیشنهاد/ توضیح»). It becomes
«اصلاح پیشنهاد قیمت» when editing an existing bid. Cancel:
``#bid_remove_btn`` («لغو پیشنهاد»).
"""

from __future__ import annotations

import re
from typing import Any

from bs4 import BeautifulSoup, Tag

from ..html_parser import clean_text
from ..site_api import ProposalFormSpec

TRIGGER_LABELS = (
    "ارسال پیشنهاد",
    "ارسال پیشنهاد/ توضیح",
    "ثبت پیشنهاد",
    "پیشنهاد بدهید",
)
TRIGGER_DENY_LABELS = (
    "ثبت پروژه",
    "ایجاد پروژه",
    "لغو پیشنهاد",
    "اصلاح پیشنهاد قیمت",
    "ویرایش پیشنهاد",
    "حذف",
    "بستن",
    "انصراف",
)
TRIGGER_HREF_TERMS = ("bid-send", "bid", "proposal")
SUBMIT_LABELS = ("ارسال پیشنهاد/ توضیح", "ارسال پیشنهاد", "اصلاح پیشنهاد قیمت")
CANCEL_LABELS = ("لغو پیشنهاد",)
MILESTONE_LABELS = ("پرداخت امن", "مرحله")

#: the offcanvas that holds the form, plus the form itself
DIALOG_SELECTORS = (
    ".js-bid-send-parent",
    "#init_message_form",
    ".offcanvas.show",
    ".offcanvas-end",
    "[role='dialog']",
)

FORM_SPEC = ProposalFormSpec(
    trigger_labels=TRIGGER_LABELS,
    trigger_deny_labels=TRIGGER_DENY_LABELS,
    trigger_href_terms=TRIGGER_HREF_TERMS,
    submit_labels=SUBMIT_LABELS,
    cancel_labels=CANCEL_LABELS,
    featured_labels=("پیشنهاد ویژه", "ویژه"),
    milestone_labels=MILESTONE_LABELS,
    amount_names=("bidAmount",),
    days_names=("deadline",),
    description_names=("message",),
    payment_prefixes=("initEscrowPercent", "expertGuaranteePercent"),
    dialog_selectors=DIALOG_SELECTORS,
    login_paths=("/login",),
)

#: the id of the form and of its final button
FORM_ID = "init_message_form"
SUBMIT_ID = "msg_submit_btn"
CANCEL_ID = "bid_remove_btn"

#: endpoints found in the page source; the send shape is not confirmed yet
BID_SEND_PATH = "/conversation/ajax/bid-send/{project_id}"
BID_REMOVE_PATH = "/conversation/ajax/bid-remove"
CHECK_CAN_SEND_PATH = "/conversation/ajax/check-user-can-send-bid"

#: the card the page renders after a bid exists
BID_CARD_ID = "bid_sent_card_custom"
BID_CARD_FIELDS = {
    "amount": "bid_amount_value_custom",
    "deadline": "bid_deadline_custom",
    "validity": "bid_validity_date_custom",
    "status": "bid_status_custom",
}

_TRIGGER_SELECTOR = "button, a, [role='button'], input[type='button'], input[type='submit']"


def _normalise(value: str) -> str:
    text = clean_text(value or "").replace("\u200c", " ").replace("ي", "ی").replace("ك", "ک")
    return re.sub(r"\s+", " ", text).strip().casefold()


def _labels(settings: dict[str, Any], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    value = settings.get(key)
    if not isinstance(value, list):
        return default
    cleaned = tuple(str(item) for item in value if str(item).strip())
    return cleaned or default


def form_spec(settings: dict[str, Any] | None = None) -> ProposalFormSpec:
    """The measured controls: ``config.yaml`` first, defaults otherwise."""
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


def _label(node: Tag) -> str:
    values = [
        node.get_text(" ", strip=True),
        node.get("aria-label"),
        node.get("title"),
        node.get("value"),
    ]
    return clean_text(" ".join(str(value) for value in values if value))


def submit_label(html: str) -> str:
    """The visible text of the final button (empty when there is no form)."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "lxml")
    node = soup.find("button", id=SUBMIT_ID) or soup.select_one(f"#{SUBMIT_ID}")
    return clean_text(_label(node))[:80] if isinstance(node, Tag) else ""


def trigger_label(html: str) -> str:
    """The visible label of the control that opens the offcanvas."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "lxml")
    wanted = [_normalise(item) for item in TRIGGER_LABELS]
    deny = [_normalise(item) for item in TRIGGER_DENY_LABELS]
    for node in soup.select(_TRIGGER_SELECTOR):
        text = _normalise(_label(node))
        if not text or any(item and item in text for item in deny):
            continue
        if any(item and item in text for item in wanted):
            return _label(node)[:80]
    return ""


def find_form(html: str) -> Tag | None:
    """``form#init_message_form`` (the only real bid form on the page)."""
    if not html:
        return None
    soup = BeautifulSoup(html, "lxml")
    form = soup.find("form", id=FORM_ID)
    if form is None:
        form = soup.find("form", attrs={"name": "init_message"})
    return form if isinstance(form, Tag) else None


def read_bid_card(html: str) -> dict[str, Any]:
    """The employer-visible bid card: amount, deadline, validity and status."""
    if not html or BID_CARD_ID not in html:
        return {}
    soup = BeautifulSoup(html, "lxml")
    card = soup.select_one(f"#{BID_CARD_ID}")
    if not isinstance(card, Tag):
        return {}
    values: dict[str, Any] = {"present": True}
    for key, node_id in BID_CARD_FIELDS.items():
        node = card.select_one(f"#{node_id}") or soup.select_one(f"#{node_id}")
        if isinstance(node, Tag):
            values[key] = clean_text(node.get_text(" ", strip=True))
    return values


def proposal_availability(html: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Can this project still take a proposal from this account?

    A rendered bid card is proof that a bid already exists. That is a quiet
    skip (state ``already_bid``), not a failure and not a second bid.
    """
    result: dict[str, Any] = {
        "available": None,
        "state": "unknown",
        "reason": "",
        "evidence": "",
        "has_trigger": False,
    }
    if not html:
        return result
    card = read_bid_card(html)
    if card:
        amount = card.get("amount") or ""
        state = card.get("status") or ""
        evidence = " ".join(item for item in (amount, state) if item)[:120]
        return {
            **result,
            "available": False,
            "state": "already_bid",
            "reason": "شما قبلاً برای این پروژه پیشنهاد داده‌اید؛ پیشنهاد دوم ثبت نمی‌شود.",
            "evidence": evidence or BID_CARD_ID,
            "card": card,
        }

    label = trigger_label(html)
    has_form = find_form(html) is not None
    result["has_trigger"] = bool(label or has_form)
    if label or has_form:
        return {**result, "available": True, "state": "open", "evidence": label or FORM_ID}
    return result


__all__ = [
    "BID_CARD_FIELDS",
    "BID_CARD_ID",
    "BID_REMOVE_PATH",
    "BID_SEND_PATH",
    "CANCEL_ID",
    "CHECK_CAN_SEND_PATH",
    "DIALOG_SELECTORS",
    "FORM_ID",
    "FORM_SPEC",
    "SUBMIT_ID",
    "find_form",
    "form_spec",
    "proposal_availability",
    "read_bid_card",
    "submit_label",
    "trigger_label",
]
