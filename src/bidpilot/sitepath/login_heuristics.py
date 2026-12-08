"""Fast, deterministic login-form discovery.

This module deliberately does not call an LLM. It inspects only controls that are
visible in the current Playwright page, creates short-lived selectors, and asks the
user only for the values needed by the form that is actually displayed.

The site may change its markup at any time, so discovery is repeated per login
attempt instead of maintaining per-site selector playbooks.
"""

from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from typing import Any
from urllib.parse import urljoin, urlsplit

from .. import obs
from .login_catalog import LoginMethodCatalog, LoginMethodSummary, parse_login_catalog
from .login_schema import LoginInput, LoginMethodOption, LoginPhase, parse_login_path

_OTP = re.compile(
    r"(?:otp|one[\s_-]?time|verification|verify|security[\s_-]?code|"
    r"\bpin\b|\bcode\b|کد|تأیید|تایید|یکبار|یک\u200cبار)",
    re.IGNORECASE,
)
_PASSWORD = re.compile(r"(?:password|passwd|passcode|رمز\s*عبور|گذرواژه)", re.IGNORECASE)
_IDENTIFIER = re.compile(
    r"(?:email|e-mail|username|user[\s_-]?name|login|phone|mobile|tel|"
    r"نام\s*کاربری|ایمیل|موبایل|تلفن|شماره)",
    re.IGNORECASE,
)
_SUBMIT = re.compile(
    r"(?:sign[\s_-]?in|log[\s_-]?in|continue|next|submit|verify|send|ثبت|تکمیل|"
    r"ورود|ادامه|مرحله\s*بعد|تأیید|تایید|ارسال|دریافت\s*کد)",
    re.IGNORECASE,
)
_NEGATIVE_BUTTON = re.compile(
    r"(?:sign[\s_-]?up|register|forgot|reset|logout|log[\s_-]?out|"
    r"ثبت\s*نام|فراموشی|بازیابی|خروج)",
    re.IGNORECASE,
)
_EXTERNAL_IDP = re.compile(
    r"(?:google|facebook|apple|microsoft|linkedin|github|twitter|"
    r"گوگل|فیس.?بوک|اپل|مایکروسافت)",
    re.IGNORECASE,
)
_VISIBLE_AUTH_TRIGGER = re.compile(
    r"(?:password|رمز\s*عبور|sms|text\s*message|email|e-mail|"
    r"one[\s_-]?time|otp|کد|پیامک|ایمیل)",
    re.IGNORECASE,
)


def _text(item: dict[str, Any]) -> str:
    fields = ("l", "aria-label", "placeholder", "autocomplete", "name", "id", "x", "c")
    return " ".join(str(item.get(key) or "") for key in fields).strip()


def _is_input(item: dict[str, Any]) -> bool:
    if item.get("t") not in {"input", "textarea"}:
        return False
    kind = str(item.get("type") or "").casefold()
    return kind not in {"hidden", "submit", "button", "reset", "image", "checkbox", "radio", "file"}


def _input_kind(
    item: dict[str, Any], *, has_password: bool, has_otp: bool, identifier_seen: bool
) -> str | None:
    kind = str(item.get("type") or "").casefold()
    evidence = _text(item)
    if kind == "password" or _PASSWORD.search(evidence):
        return "password"
    if _OTP.search(evidence):
        return "otp"
    if kind == "email" or kind == "tel" or _IDENTIFIER.search(evidence):
        return "identifier"
    if kind in {"text", "number", "search", "tel", "email"}:
        if not identifier_seen and (has_password or has_otp or kind in {"tel", "email"}):
            return "identifier"
        if not identifier_seen:
            return "identifier"
        return "extra"
    if item.get("t") == "textarea" and not identifier_seen:
        return "identifier"
    return None


def _button_score(item: dict[str, Any]) -> int:
    if item.get("t") not in {"button", "input", "a"} and item.get("role") != "button":
        return -1
    typ = str(item.get("type") or "").casefold()
    text = _text(item)
    if _NEGATIVE_BUTTON.search(text):
        return -1
    if typ == "submit":
        return 100
    if _SUBMIT.search(text):
        return 80
    return -1


def _method_identity(kinds: list[str], button_text: str = "") -> tuple[str, str, str]:
    if "password" in kinds:
        return "password", "ورود با رمز عبور", "شناسه و رمز عبور"
    if "otp" in kinds:
        if re.search(r"(?:email|ایمیل)", button_text, re.IGNORECASE):
            return "email_otp", "ورود با کد ایمیل", "کد یک‌بارمصرف ایمیل"
        return "otp", "ورود با کد یک‌بارمصرف", "کد تأیید یک‌بارمصرف"
    if re.search(r"(?:sms|پیامک|موبایل|تلفن|phone|mobile|tel)", button_text, re.IGNORECASE):
        return "sms", "ورود با پیامک", "شماره موبایل و کد پیامکی"
    return "credentials", "ورود با شناسه", "ایمیل، شماره موبایل یا نام کاربری"


def _phase_candidates(items: list[dict[str, Any]]) -> list[tuple[LoginPhase, str, str, str]]:
    """Build safe phases for visible form groups, preferring explicit submit controls."""
    groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        is_submit_input = item.get("t") == "input" and str(item.get("type") or "").casefold() in {
            "submit",
            "image",
        }
        if (
            _is_input(item)
            or is_submit_input
            or item.get("t") in {"button", "a"}
            or item.get("role") == "button"
        ):
            groups[int(item.get("f", -1))].append(item)

    candidates: list[tuple[LoginPhase, str, str, str]] = []
    selector_counts: dict[str, int] = defaultdict(int)
    for item in items:
        selector = str(item.get("s") or "")
        if selector:
            selector_counts[selector] += 1
    has_form_controls = any(
        index >= 0 and any(_is_input(item) for item in group) for index, group in groups.items()
    )
    for form_index, group in groups.items():
        # Do not combine unrelated, unowned widgets when the page already
        # exposes a real credential form.
        if form_index < 0 and has_form_controls:
            continue
        fields = [
            item
            for item in group
            if _is_input(item) and item.get("s") and selector_counts.get(str(item["s"])) == 1
        ]
        buttons = [
            item
            for item in group
            if _button_score(item) >= 0 and item.get("s") and selector_counts.get(str(item["s"])) == 1
        ]
        if not fields or not buttons:
            continue

        field_text = " ".join(_text(item) for item in fields)
        has_password = any(
            str(item.get("type") or "").casefold() == "password" or _PASSWORD.search(_text(item))
            for item in fields
        )
        has_otp = any(_OTP.search(_text(item)) for item in fields)
        inputs: list[LoginInput] = []
        identifier_seen = False
        for item in fields:
            field_kind = _input_kind(
                item,
                has_password=has_password,
                has_otp=has_otp,
                identifier_seen=identifier_seen,
            )
            if field_kind is None:
                continue
            if field_kind == "identifier":
                identifier_seen = True
                label = "ایمیل یا نام کاربری"
                if re.search(r"(?:phone|mobile|tel|موبایل|تلفن|شماره)", _text(item), re.IGNORECASE):
                    label = "شماره موبایل"
                elif re.search(r"(?:email|ایمیل)", _text(item), re.IGNORECASE):
                    label = "آدرس ایمیل"
            elif field_kind == "password":
                label = "رمز عبور"
            elif field_kind == "otp":
                label = "کد تأیید"
            else:
                label = str(
                    item.get("l") or item.get("aria-label") or item.get("placeholder") or "اطلاعات تکمیلی"
                )
                label = re.sub(r"[\x00-\x1f<>{}\\]", " ", label).strip()[:70] or "اطلاعات تکمیلی"
                if len(label) < 2:
                    label = "اطلاعات تکمیلی"
            inputs.append(LoginInput(kind=field_kind, label=label, selector=str(item["s"])))
        # Later authentication screens commonly contain only a password or
        # only an OTP field. Do not require the identifier to be repeated.
        if not inputs:
            continue

        ranked_buttons = sorted(buttons, key=_button_score, reverse=True)
        submit = ranked_buttons[0]
        if _button_score(submit) < 80:
            continue
        submit_selector = str(submit["s"])
        button_text = _text(submit)
        method_id, _label, _description = _method_identity(
            [item.kind for item in inputs], field_text + " " + button_text
        )
        phase = LoginPhase(inputs=inputs, submit_selector=submit_selector)
        candidates.append((phase, method_id, field_text, button_text))

    candidates.sort(
        key=lambda item: (
            "password" in [field.kind for field in item[0].inputs],
            "otp" in [field.kind for field in item[0].inputs],
            len(item[0].inputs),
            _SUBMIT.search(item[3]) is not None,
        ),
        reverse=True,
    )
    return candidates


def _items_from_snapshot(value: str) -> list[dict[str, Any]]:
    _, separator, body = value.rpartition("\n")
    if not separator:
        return []
    try:
        raw = json.loads(body)
    except (TypeError, ValueError):
        return []
    return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []


async def _visible_items(page: Any, site: str) -> list[dict[str, Any]]:
    # Reuse the privacy-safe collector: field values, hidden inputs, cookies,
    # tokens and arbitrary text are never sent to any model or saved.
    from .login_learner import snapshot

    return _items_from_snapshot(await snapshot(page, site=site))


def _safe_same_site_target(href: str, page_url: str) -> bool:
    if not href:
        return True
    target = urlsplit(urljoin(page_url, href))
    origin = urlsplit(page_url)
    if target.scheme not in {"http", "https"} or not target.hostname or not origin.hostname:
        return False
    host = target.hostname.casefold()
    base = origin.hostname.casefold()
    return host == base or host.endswith("." + base)


def _trigger_method(item: dict[str, Any], page_url: str) -> LoginMethodSummary | None:
    if not item.get("s") or (
        item.get("t") not in {"button", "a"} and item.get("role") not in {"tab", "button"}
    ):
        return None
    text = _text(item)
    if not text or _EXTERNAL_IDP.search(text) or _NEGATIVE_BUTTON.search(text):
        return None
    if not _VISIBLE_AUTH_TRIGGER.search(text) or not _safe_same_site_target(
        str(item.get("href") or ""), page_url
    ):
        return None
    if re.search(r"(?:sms|پیامک|موبایل|phone)", text, re.IGNORECASE):
        method_id, label, description = "sms", "ورود با پیامک", "شماره موبایل و کد پیامکی"
    elif _OTP.search(text):
        method_id, label, description = "otp", "ورود با کد یک‌بارمصرف", "کد تأیید یک‌بارمصرف"
    elif re.search(r"(?:email|ایمیل)", text, re.IGNORECASE):
        method_id, label, description = "email_otp", "ورود با کد ایمیل", "کد یک‌بارمصرف ایمیل"
    elif _PASSWORD.search(text):
        method_id, label, description = "password", "ورود با رمز عبور", "نام کاربری و رمز عبور"
    else:
        return None
    return LoginMethodSummary(
        id=method_id,
        label=label,
        description=description,
        trigger_selector=str(item["s"]),
    )


async def discover_login_methods(page: Any, llm: Any, site: str) -> LoginMethodCatalog | None:
    """Discover the currently visible choices using DOM evidence only (no LLM call)."""
    from .login_learner import has_captcha

    page_url = str(getattr(page, "url", "") or "")
    parsed = urlsplit(page_url)
    if await has_captcha(page):
        obs.event("login_runtime_discovery_blocked", logging.WARNING, site=site, reason="captcha")
        return None

    items = await _visible_items(page, site)
    phases = _phase_candidates(items)
    methods: list[LoginMethodSummary] = []
    recommended_id = ""
    if phases:
        _phase, _detected_id, _fields, button_text = phases[0]
        method_id, label, description = _method_identity(
            [item.kind for item in phases[0][0].inputs], _fields + " " + button_text
        )
        methods.append(LoginMethodSummary(id=method_id, label=label, description=description))
        recommended_id = method_id

    for item in items:
        if item.get("s") == (phases[0][0].submit_selector if phases else ""):
            continue
        candidate = _trigger_method(item, page_url)
        if candidate is None or candidate.id == recommended_id:
            continue
        if any(existing.id == candidate.id for existing in methods):
            continue
        methods.append(candidate)
        if len(methods) >= 4:
            break

    if not methods:
        obs.event(
            "login_runtime_discovery_failed",
            logging.WARNING,
            site=site,
            reason="no_visible_login_form_or_method_trigger",
            control_count=len(items),
        )
        return None

    if not recommended_id:
        recommended_id = methods[0].id
    catalog = parse_login_catalog(
        {
            "site": site,
            "login_path": parsed.path or "/login",
            "methods": [item.model_dump(mode="json") for item in methods],
            "recommended_method_id": recommended_id,
            "recommendation_reason": "بر اساس فرم و گزینه‌های قابل مشاهده در صفحه ورود",
        },
        site=site,
    )
    obs.event(
        "login_runtime_discovery_completed",
        logging.INFO,
        site=site,
        method_count=len(catalog.methods),
        recommended_method_id=catalog.recommended_method_id,
        controls=len(items),
        llm_used=False,
    )
    return catalog


async def describe_selected_login_method(
    page: Any,
    llm: Any,
    site: str,
    method: LoginMethodSummary,
):
    """Describe the selected, currently visible form without a model request."""
    from .login_learner import LoginLearnOutcome, has_captcha

    if await has_captcha(page):
        return LoginLearnOutcome(reason="captcha", captcha=True)
    items = await _visible_items(page, site)
    candidates = _phase_candidates(items)
    if not candidates:
        obs.event(
            "login_runtime_form_not_found",
            logging.WARNING,
            site=site,
            method_id=method.id,
            control_count=len(items),
        )
        return LoginLearnOutcome(reason="no_safe_visible_form", transient=True)

    phase, detected_id, _fields, button_text = candidates[0]
    kinds = [item.kind for item in phase.inputs]
    method_id = method.id or detected_id
    option = LoginMethodOption(
        id=method_id,
        label=method.label,
        description=method.description,
        phases=[phase],
        logged_in_markers=["خروج از حساب", "خروج", "logout", "sign out"],
        user_note="اطلاعات ورود این سایت را وارد کن.",
        expects_more=not any(item.kind == "password" for item in phase.inputs)
        and any(item.kind == "identifier" for item in phase.inputs)
        and bool(_SUBMIT.search(button_text)),
    )
    parsed = urlsplit(str(getattr(page, "url", "") or ""))
    path = parse_login_path(
        {
            "site": site,
            "login_path": parsed.path or "/login",
            "phases": [phase.model_dump(mode="json")],
            "methods": [option.model_dump(mode="json")],
            "active_method_id": method_id,
            "logged_in_markers": option.logged_in_markers,
            "user_note": option.user_note,
            "expects_more": option.expects_more,
            "origin": "learned",
        },
        site=site,
    )
    obs.event(
        "login_runtime_form_detected",
        logging.INFO,
        site=site,
        method_id=method_id,
        input_count=len(phase.inputs),
        input_kinds=kinds,
        llm_used=False,
    )
    from .login_learner import LoginLearnOutcome

    return LoginLearnOutcome(path=path, reason="runtime_detected")


async def describe_next_phase(page: Any, llm: Any, *, site: str = "") -> tuple[LoginPhase | None, bool, str]:
    """Recognize a newly-rendered credential/OTP form using the current DOM."""
    items = await _visible_items(page, site)
    candidates = _phase_candidates(items)
    if not candidates:
        return None, False, "no_next_phase"
    phase = candidates[0][0]
    obs.event(
        "login_runtime_next_phase_detected",
        logging.INFO,
        site=site,
        input_count=len(phase.inputs),
        input_kinds=[item.kind for item in phase.inputs],
        llm_used=False,
    )
    return phase, False, "ok"


__all__ = ["discover_login_methods", "describe_next_phase", "describe_selected_login_method"]
