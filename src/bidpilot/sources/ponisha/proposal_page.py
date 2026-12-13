"""Ponisha's proposal page: the trigger, the availability rules and the form.

The project page is a Next.js shell. There is no ``<form>`` until the
«ارسال پیشنهاد» control is clicked; the amount, days, milestone payments and
the text then live in a modal. Every label and control name below was measured
on the real site, so this file — not the core — owns them.
"""

from __future__ import annotations

import re
from typing import Any

from bs4 import BeautifulSoup, Tag

from ..html_parser import clean_text
from ..site_api import ProposalFormSpec

#: labels of the control that opens the proposal form
TRIGGER_LABELS = (
    "ارسال پیشنهاد",
    "ارسال درخواست",
    "پیشنهاد بدهید",
    "پیشنهاد خود را ثبت",
    "submit proposal",
    "send proposal",
    "place bid",
)
#: an employer control («post a project») or the modal's own submit is never the trigger
TRIGGER_DENY_LABELS = (
    "ثبت پروژه",
    "ایجاد پروژه",
    "پروژه جدید",
    "create-project",
    "new-project",
    "post a project",
    "post-project",
    "ثبت پیشنهاد",
    "پیشنهاد ویژه",
    "حذف",
    "بستن",
    "انصراف",
)
TRIGGER_HREF_TERMS = ("proposal", "offer", "bid")

#: the containers Ponisha uses for the proposal dialog (MUI/React)
DIALOG_SELECTORS = (
    "[role='dialog']",
    "[role='alertdialog']",
    "dialog[open]",
    ".MuiDialog-root",
    ".MuiModal-root",
)

#: the measured controls of the real proposal modal
FORM_SPEC = ProposalFormSpec(
    trigger_labels=TRIGGER_LABELS,
    trigger_deny_labels=TRIGGER_DENY_LABELS,
    trigger_href_terms=TRIGGER_HREF_TERMS,
    submit_labels=("ثبت پیشنهاد", "ارسال پیشنهاد"),
    cancel_labels=("لغو", "انصراف", "بستن"),
    featured_labels=("پیشنهاد ویژه", "ویژه"),
    milestone_labels=("پرداخت امن", "مرحله"),
    amount_names=("amount",),
    days_names=("days",),
    description_names=("description",),
    payment_prefixes=("payments",),
    dialog_selectors=DIALOG_SELECTORS,
    login_paths=("/users/login", "/login"),
)

#: evidence that the employer already picked a proposal
_AWARDED_MARKERS = (
    "کارفرما این پیشنهاد را انتخاب کرده",
    "این پیشنهاد را انتخاب کرده است",
    "پیشنهاد را انتخاب کرده است",
    "پروژه واگذار شد",
    "پروژه واگذار شده",
    "پروژه بسته شد",
    "پروژه بسته شده",
    "انتخاب پیشنهاد انجام شده",
    "انتخاب پیشنهادها انجام شد",
    "employer has selected a proposal",
    "project has been awarded",
)
#: evidence that the bidding window is over
_CLOSED_MARKERS = (
    "فرصت ارسال پیشنهاد به پایان",
    "مهلت ارسال پیشنهاد به پایان",
    "زمان ارسال پیشنهاد تمام شده",
    "این پروژه دیگر پیشنهاد نمی‌پذیرد",
    "امکان ارسال پیشنهاد برای این پروژه وجود ندارد",
    "bidding is closed",
)
#: the countdown block shown while a project still takes proposals
_OPEN_WINDOW_MARKER = "زمان باقی‌مانده برای ارسال پیشنهاد"

_AWARDED_REASON = "کارفرما پیشنهاد موردنظرش را انتخاب کرده است؛ این پروژه پیشنهاد تازه نمی‌پذیرد."
_CLOSED_REASON = "زمان ارسال پیشنهاد این پروژه تمام شده است؛ پیشنهاد تازه ثبت نمی‌شود."
_NO_TRIGGER_REASON = (
    "صفحهٔ پروژه نه دکمهٔ «ارسال پیشنهاد» دارد و نه زمان باقی‌مانده؛ یعنی پروژه پیشنهاد نمی‌پذیرد."
)

_TRIGGER_SELECTOR = "button, a, [role='button'], input[type='button'], input[type='submit']"


def form_spec(settings: dict[str, Any] | None = None) -> ProposalFormSpec:
    """The form controls: config values first, measured defaults otherwise."""
    cfg = dict(settings or {})

    def labels(key: str, default: tuple[str, ...]) -> tuple[str, ...]:
        value = cfg.get(key)
        if not isinstance(value, list):
            return default
        cleaned = tuple(str(item) for item in value if str(item).strip())
        return cleaned or default

    return ProposalFormSpec(
        trigger_labels=labels("trigger_labels", FORM_SPEC.trigger_labels),
        trigger_deny_labels=labels("trigger_deny_labels", FORM_SPEC.trigger_deny_labels),
        trigger_href_terms=labels("trigger_href_terms", FORM_SPEC.trigger_href_terms),
        submit_labels=labels("submit_labels", FORM_SPEC.submit_labels),
        cancel_labels=labels("cancel_labels", FORM_SPEC.cancel_labels),
        featured_labels=labels("featured_labels", FORM_SPEC.featured_labels),
        milestone_labels=labels("milestone_labels", FORM_SPEC.milestone_labels),
        amount_names=labels("amount_names", FORM_SPEC.amount_names),
        days_names=labels("days_names", FORM_SPEC.days_names),
        description_names=labels("description_names", FORM_SPEC.description_names),
        payment_prefixes=labels("payment_prefixes", FORM_SPEC.payment_prefixes),
        dialog_selectors=labels("dialog_selectors", FORM_SPEC.dialog_selectors),
        login_paths=labels("login_paths", FORM_SPEC.login_paths),
    )


def _normalized(value: str) -> str:
    return clean_text(value).replace("\u200c", " ").replace("ي", "ی").replace("ك", "ک").casefold()


def _trigger_label(node: Tag) -> str:
    values = [
        node.get_text(" ", strip=True),
        node.get("aria-label"),
        node.get("title"),
        node.get("value"),
    ]
    return clean_text(" ".join(str(value) for value in values if value))


def is_proposal_trigger_label(text: str | None) -> bool:
    """True for «ارسال پیشنهاد»-style labels, never for «ثبت پروژه»."""
    normalized = _normalized(text or "")
    if not normalized:
        return False
    if any(_normalized(bad) in normalized for bad in TRIGGER_DENY_LABELS):
        return False
    return any(_normalized(label) in normalized for label in TRIGGER_LABELS)


def _triggers_in_soup(soup: BeautifulSoup) -> list[Tag]:
    triggers: list[Tag] = []
    seen: set[int] = set()
    for node in soup.select(_TRIGGER_SELECTOR):
        if id(node) in seen or not is_proposal_trigger_label(_trigger_label(node)):
            continue
        if node.find_parent("form") is not None and node.get("type") not in ("submit", "button"):
            continue
        seen.add(id(node))
        triggers.append(node)
    return triggers


def find_proposal_triggers(html: str) -> list[Tag]:
    """Every control that opens the proposal form, in page order."""
    if not html:
        return []
    return _triggers_in_soup(BeautifulSoup(html, "lxml"))


def _css_attr_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _trigger_candidate_selectors(node: Tag) -> list[str]:
    tag = node.name
    selectors: list[str] = []
    node_id = clean_text(str(node.get("id") or ""))
    if node_id and re.fullmatch(r"[A-Za-z][\w-]*", node_id):
        selectors.append(f"#{node_id}")
    for attr in ("data-testid", "data-test", "data-cy", "name"):
        value = clean_text(str(node.get(attr) or ""))
        if value:
            selectors.append(f"{tag}[{attr}='{_css_attr_value(value)}']")
    for attr in ("aria-label", "title"):
        value = clean_text(str(node.get(attr) or ""))
        if value:
            selectors.append(f"{tag}[{attr}='{_css_attr_value(value)}']")
    classes = node.get("class") or []
    if not isinstance(classes, list):
        classes = [str(classes)]
    stable = [
        cls
        for cls in (str(c) for c in classes)
        if cls and not cls.startswith(("css-", "sc-")) and re.fullmatch(r"[A-Za-z][\w-]*", cls)
    ]
    for count in (1, 2, 3):
        if len(stable) >= count:
            selectors.append(tag + "".join(f".{cls}" for cls in stable[:count]))
    return selectors


def proposal_trigger_selector(html: str) -> str:
    """A unique CSS selector for the single trigger ("" when none/ambiguous)."""
    soup = BeautifulSoup(html or "", "lxml")
    for node in _triggers_in_soup(soup):
        for selector in _trigger_candidate_selectors(node):
            try:
                matches = soup.select(selector)
            except Exception:  # invalid selector should never break the flow
                continue
            if len(matches) == 1 and matches[0] is node:
                return selector
    return ""


def proposal_trigger_label(html: str) -> str:
    triggers = find_proposal_triggers(html)
    return _trigger_label(triggers[0])[:60] if triggers else ""


def proposal_availability(html: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Can this Ponisha project still take a new proposal?

    ``state`` is ``awarded``, ``closed``, ``open`` or ``unknown``. Only explicit
    evidence closes a project.
    """
    settings = settings or {}
    result: dict[str, Any] = {
        "available": None,
        "state": "unknown",
        "reason": "",
        "evidence": "",
        "has_trigger": False,
    }
    if not html:
        return result
    soup = BeautifulSoup(html, "lxml")
    body = _normalized(clean_text(soup.get_text(" ", strip=True))[:120_000])
    for marker in _AWARDED_MARKERS:
        if _normalized(marker) in body:
            return {
                **result,
                "available": False,
                "state": "awarded",
                "reason": _AWARDED_REASON,
                "evidence": marker,
            }
    for marker in _CLOSED_MARKERS:
        if _normalized(marker) in body:
            return {
                **result,
                "available": False,
                "state": "closed",
                "reason": _CLOSED_REASON,
                "evidence": marker,
            }

    has_trigger = bool(find_proposal_triggers(html))
    has_window = _normalized(_OPEN_WINDOW_MARKER) in body
    result["has_trigger"] = has_trigger
    if has_trigger or has_window:
        return {**result, "available": True, "state": "open"}
    if settings.get("require_proposal_markers"):
        return {
            **result,
            "available": False,
            "state": "closed",
            "reason": _NO_TRIGGER_REASON,
            "evidence": "no_proposal_trigger_and_no_countdown",
        }
    return result


__all__ = [
    "DIALOG_SELECTORS",
    "FORM_SPEC",
    "form_spec",
    "TRIGGER_LABELS",
    "find_proposal_triggers",
    "is_proposal_trigger_label",
    "proposal_availability",
    "proposal_trigger_label",
    "proposal_trigger_selector",
]
