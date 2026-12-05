"""AI analysis of a login page: which values must the user provide, and what to click.

Runs on the *user's* machine with the user's own LLM key. The page is opened without any
credentials, so nothing secret can reach the model; the snapshot has no hidden inputs and
no field values.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from .. import obs
from ..jsonparse import parse_json_object
from ..logging_utils import scrub_sensitive
from ..sources import browser_submit as bs
from .login_catalog import LoginMethodCatalog, LoginMethodSummary, parse_login_catalog
from .login_schema import LoginMethodOption, LoginPath, LoginPhase, parse_login_path
from .schema import PlaybookError

log = logging.getLogger(__name__)

_SNAPSHOT_CHARS = 5500
_CAPTCHA_JS = """
() => {
  const sel = 'iframe[src*="recaptcha"],iframe[src*="hcaptcha"],iframe[src*="turnstile"],iframe[src*="captcha"],'
    + '.g-recaptcha,.h-captcha,.cf-turnstile,[data-sitekey],img[src*="captcha" i],input[name*="captcha" i]';
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) return true;
  }
  return false;
}
"""
_SNAPSHOT_JS = """
() => {
  const vis = (el) => {
    try {
      const r = el.getBoundingClientRect(), s = getComputedStyle(el);
      return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
    } catch (_) { return false; }
  };
  const forms = Array.from(document.forms || []);
  const selectorFor = (el) => {
    const unique = (selector) => {
      try { return document.querySelectorAll(selector).length === 1; } catch (_) { return false; }
    };
    const escapeIdent = (value) => {
      if (typeof CSS !== 'undefined' && typeof CSS.escape === 'function') return CSS.escape(value);
      return '';
    };
    const id = el.getAttribute('id') || '';
    const escapedId = id ? escapeIdent(id) : '';
    if (escapedId) {
      const candidate = '#' + escapedId;
      if (unique(candidate)) return candidate;
    }
    const parts = [];
    let node = el;
    while (node && node.nodeType === 1) {
      let part = node.tagName.toLowerCase();
      const nodeId = node.getAttribute('id') || '';
      const safeNodeId = nodeId ? escapeIdent(nodeId) : '';
      if (safeNodeId) {
        const candidate = '#' + safeNodeId;
        if (unique(candidate)) { parts.unshift(candidate); break; }
      }
      const parent = node.parentElement;
      if (parent) {
        const siblings = Array.from(parent.children).filter(child => child.tagName === node.tagName);
        if (siblings.length > 1) part += ':nth-of-type(' + (siblings.indexOf(node) + 1) + ')';
      }
      parts.unshift(part);
      node = parent;
    }
    const candidate = parts.join(' > ');
    return unique(candidate) && document.querySelector(candidate) === el ? candidate : '';
  };
  const out = [];
  const nodes = document.querySelectorAll('input,textarea,select,button,a,[role=tab],[role=button],label,form');
  for (const el of nodes) {
    try {
      const tag = el.tagName.toLowerCase(), type = (el.getAttribute('type') || '').toLowerCase();
      if (tag === 'input' && type === 'hidden') continue;
      if (tag !== 'form' && !vis(el)) continue;
      const item = {t: tag};
      for (const a of ['id', 'name', 'type', 'placeholder', 'autocomplete', 'inputmode', 'for', 'role', 'aria-label', 'href', 'action']) {
        const v = el.getAttribute(a); if (v) item[a] = v.slice(0, 70);
      }
      const cls = (el.getAttribute('class') || '').split(/\\s+/).filter(Boolean).slice(0, 3).join('.');
      if (cls) item.c = cls.slice(0, 50);
      if (tag === 'label' || tag === 'button' || tag === 'a' || el.getAttribute('role')) {
        const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim(); if (txt) item.x = txt.slice(0, 50);
      }
      if (tag === 'form') {
        item.f = forms.indexOf(el);
      } else if (['input', 'textarea', 'select', 'button', 'a'].includes(tag) || el.getAttribute('role')) {
        const form = el.form || el.closest('form');
        item.f = form ? forms.indexOf(form) : -1;
        try { item.s = selectorFor(el); } catch (_) { item.s = ''; }
      }
      out.push(item);
      if (out.length >= 60) break;
    } catch (_) {
      // Ignore one unusual control; a single malformed widget must not abort the page snapshot.
    }
  }
  return out;
}
"""
_SNAPSHOT_FALLBACK_JS = """
() => {
  const forms = Array.from(document.forms || []);
  const isVisible = (el) => {
    try {
      const rect = el.getBoundingClientRect();
      const style = getComputedStyle(el);
      return rect.width > 0 && rect.height > 0 && style.display !== 'none' && style.visibility !== 'hidden';
    } catch (_) { return false; }
  };
  const selectorFor = (el) => {
    const parts = [];
    let node = el;
    while (node && node.nodeType === 1) {
      let part = node.tagName.toLowerCase();
      const parent = node.parentElement;
      if (parent) {
        const siblings = Array.from(parent.children).filter(child => child.tagName === node.tagName);
        if (siblings.length > 1) part += ':nth-of-type(' + (siblings.indexOf(node) + 1) + ')';
      }
      parts.unshift(part);
      const candidate = parts.join(' > ');
      try {
        if (document.querySelectorAll(candidate).length === 1 && document.querySelector(candidate) === el) {
          return candidate;
        }
      } catch (_) {}
      node = parent;
    }
    return '';
  };
  const out = [];
  const nodes = document.querySelectorAll('input,textarea,select,button,a,[role=tab],[role=button],label,form');
  for (const el of nodes) {
    try {
      const tag = el.tagName.toLowerCase(), type = (el.getAttribute('type') || '').toLowerCase();
      if (tag === 'input' && type === 'hidden') continue;
      if (tag !== 'form' && !isVisible(el)) continue;
      const item = {t: tag};
      for (const attr of ['id', 'name', 'type', 'placeholder', 'autocomplete', 'inputmode', 'for', 'role', 'aria-label', 'href', 'action']) {
        const value = el.getAttribute(attr);
        if (value) item[attr] = value.slice(0, 70);
      }
      if (tag === 'label' || tag === 'button' || tag === 'a' || el.getAttribute('role')) {
        item.x = String(el.innerText || '').trim().slice(0, 50);
      }
      if (tag === 'form') {
        item.f = forms.indexOf(el);
      } else {
        const form = el.form || el.closest('form');
        item.f = form ? forms.indexOf(form) : -1;
        item.s = selectorFor(el);
      }
      out.push(item);
      if (out.length >= 60) break;
    } catch (_) {}
  }
  return out;
}
"""
_SNAPSHOT_FACTS_JS = """
() => {
  const selectors = 'input,textarea,select,button,a,[role=tab],[role=button],label,form';
  const visible = (el) => {
    try {
      const r = el.getBoundingClientRect(), s = getComputedStyle(el);
      return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden';
    } catch (_) { return false; }
  };
  const nodes = Array.from(document.querySelectorAll(selectors));
  return {
    ready_state: document.readyState || '',
    body_present: Boolean(document.body),
    title_chars: String(document.title || '').length,
    forms: document.forms ? document.forms.length : 0,
    inputs: document.querySelectorAll('input:not([type=hidden]),textarea,select').length,
    buttons: document.querySelectorAll('button,[role=button]').length,
    links: document.querySelectorAll('a,[role=tab]').length,
    visible_controls: nodes.filter(visible).length,
    scripts: document.scripts ? document.scripts.length : 0,
    frames: document.querySelectorAll('iframe').length
  };
}
"""

_SYSTEM = (
    "You analyse a website's LOGIN page and tell a robot which values a person must type and which "
    "elements to use. Answer with ONE JSON object only. Use only elements present in the snapshot."
)

_FIELDS_DOC = """Each input: {"kind":"identifier|password|otp|extra","label":"<Persian label for the user>",
"selector":"<css>","hint":"<short Persian example, optional>"}.
- identifier = username / email / phone number; password = the password; otp = a one-time code (SMS/email);
  extra = anything else the user must type.
- label must be natural Persian shown to the user (e.g. «شماره موبایل», «نام کاربری یا ایمیل», «رمز عبور», «کد پیامکی»).
- Every visible interactive control includes an "s" field: this is the exact, locally generated CSS selector for that element. Only non-empty "s" values are selectable. Use ONLY an exact "s" value from the snapshot; never construct or guess a selector.
- Every interactive control includes "f": its owning form index, or -1 when it is not inside a form. For a normal HTML form, every input and the submit control MUST have the same non-negative "f". A JavaScript login without a form may use controls whose "f" is -1."""

_PAGE_PROMPT = f"""Analyse this marketplace's login page. Identify EVERY distinct login method visibly offered by the site.
{_FIELDS_DOC}
Use only controls and labels that appear in the snapshot. Never invent fields, selectors, URLs, steps or alternative methods.
Descriptions and user_note must explain only the observed steps and requested fields. Do not claim encryption, HTTPS security, MFA strength, privacy or storage guarantees; those are explained separately by the bot.
Recognize the exact site-specific requirements: username, email, phone, password, SMS code, email code, or other visible field.
Do NOT choose one method on behalf of the user. Return each safe available method as a separate option with a concise Persian label and explanation, but return NO MORE THAN FOUR methods. Every method must contain at least one phase, and every phase must contain at least one real visible input plus a submit control. If a candidate method cannot be fully described from the snapshot, omit that method rather than returning empty inputs.
Do NOT propose bypassing CAPTCHA, MFA, rate limits, OAuth provider security, or other access controls. If a method requires a third-party identity provider or CAPTCHA, describe it as unsupported/manual rather than automating it.
Answer with one JSON object:
{{
  "login_path": "<same-host path of this page, e.g. /login>",
  "methods": [
    {{
      "id": "password",
      "label": "ورود با نام کاربری و رمز",
      "description": "نام کاربری و رمز عبور حساب را وارد می‌کنی",
      "phases": [{{"pre_clicks": [], "inputs": [...], "submit_selector": "<css>"}}],
      "expects_more": false,
      "logged_in_markers": ["<text visible only after successful login>"],
      "user_note": "<friendly Persian explanation>"
    }},
    {{
      "id": "sms",
      "label": "ورود با کد پیامکی",
      "description": "شماره موبایل و سپس کد پیامکی",
      "phases": [{{"pre_clicks": [], "inputs": [...], "submit_selector": "<css>"}}],
      "expects_more": true,
      "logged_in_markers": ["<text visible only after successful login>"],
      "user_note": "<friendly Persian explanation>"
    }}
  ],
  "phases": [{{"pre_clicks": [], "inputs": [...], "submit_selector": "<css>"}}],
  "expects_more": false,
  "logged_in_markers": ["<text visible only after successful login>"],
  "user_note": "<friendly Persian explanation>"
}}
The top-level phases must match the first method and are retained for compatibility. Include only methods actually evidenced by the snapshot; at least one method must be present. If the page is not a login page or login is impossible, answer {{"blocked":"<short reason>"}}."""


_NEXT_PHASE_PROMPT = f"""The robot just submitted the previous login screen and the site now shows the next screen.
Describe ONLY this next screen (usually: a verification code the user receives).
{_FIELDS_DOC}
Choose input and submit controls from the visible snapshot only. Their exact selector is the "s" field; copy it character-for-character.
For an HTML form, choose inputs and the submit control with the same non-negative "f" form index. Do not mix controls from separate forms.
For a JavaScript-driven screen without a form, all chosen controls may have "f": -1.
Answer: {{"phase":{{"pre_clicks":[],"inputs":[...],"submit_selector":"<exact s value>"}},"expects_more":false}}
If a visible site notice explicitly rejects the submitted identifier/code, answer {{"blocked":"rejected"}}.
If there is no further input and no explicit rejection notice, answer {{"blocked":"no_next_phase"}}.
If the next step cannot be identified safely from the visible controls, answer {{"blocked":"unrecognized"}}.
Never use "rejected" unless the page visibly says the submitted value was rejected. Never invent selectors, field names, steps, or URLs."""


@dataclass
class LoginLearnOutcome:
    path: LoginPath | None = None
    reason: str = ""
    captcha: bool = False
    transient: bool = False
    log: list[str] = field(default_factory=list)


async def has_captcha(page: Any) -> bool:
    try:
        return bool(await page.evaluate(_CAPTCHA_JS))
    except Exception:  # noqa: BLE001
        return False


def _safe_error_text(exc: Exception, limit: int = 220) -> str:
    """A short exception summary safe for terminal diagnostics (never a traceback or page data)."""
    text = " ".join(str(exc).split())
    return scrub_sensitive(text)[:limit]


async def _page_facts(page: Any) -> dict[str, Any]:
    try:
        result = await page.evaluate(_SNAPSHOT_FACTS_JS)
        return result if isinstance(result, dict) else {}
    except Exception:
        return {}


def _snapshot_stats(snapshot_text: str) -> dict[str, int]:
    try:
        _, separator, body = snapshot_text.rpartition("\n")
        items = json.loads(body) if separator else []
        if not isinstance(items, list):
            items = []
        items = [item for item in items if isinstance(item, dict)]
    except (TypeError, ValueError):
        items = []
    return {
        "controls": len(items),
        "forms": sum(1 for item in items if item.get("t") == "form"),
        "inputs": sum(1 for item in items if item.get("t") in {"input", "textarea", "select"}),
        "buttons": sum(1 for item in items if item.get("t") in {"button", "a"}),
        "selector_candidates": sum(1 for item in items if item.get("s")),
    }


async def snapshot(page: Any, site: str = "") -> str:
    """Build a privacy-safe DOM inventory; fall back to a simpler collector on JS errors."""
    started = time.monotonic()
    page_url = str(getattr(page, "url", "") or "")
    parsed_url = urlsplit(page_url)
    facts: dict[str, Any] = {}
    items: list[dict[str, Any]] = []
    primary_error: Exception | None = None

    try:
        items = await page.evaluate(_SNAPSHOT_JS)
        if not isinstance(items, list):
            raise TypeError("snapshot script returned a non-list result")
    except Exception as exc:  # noqa: BLE001 - record the exact safe failure then try a simpler script
        primary_error = exc
        facts = await _page_facts(page)
        is_closed = False
        try:
            is_closed = bool(page.is_closed())
        except Exception:
            pass
        try:
            frame_count = len(page.frames)
        except Exception:
            frame_count = 0
        obs.event(
            "login_snapshot_dom_error",
            logging.WARNING,
            site=site,
            stage="primary_collector",
            error_type=type(exc).__name__,
            error_message=_safe_error_text(exc),
            host=parsed_url.hostname or "",
            path=parsed_url.path or "",
            page_closed=is_closed,
            frame_count=frame_count,
            **facts,
        )
        try:
            items = await page.evaluate(_SNAPSHOT_FALLBACK_JS)
            if not isinstance(items, list):
                raise TypeError("fallback snapshot returned a non-list result")
            obs.event(
                "login_snapshot_fallback_succeeded",
                logging.INFO,
                site=site,
                controls=len(items),
                selector_candidates=sum(1 for item in items if item.get("s")),
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
        except Exception as fallback_exc:  # noqa: BLE001 - fail closed if neither collector works
            items = []
            obs.event(
                "login_snapshot_fallback_failed",
                logging.ERROR,
                site=site,
                error_type=type(fallback_exc).__name__,
                error_message=_safe_error_text(fallback_exc),
                host=parsed_url.hostname or "",
                path=parsed_url.path or "",
                **facts,
            )

    try:
        ctx = await bs._page_context(page)
    except Exception as exc:  # noqa: BLE001 - page context is supplemental, not required for the DOM inventory
        ctx = {}
        obs.event(
            "login_snapshot_context_error",
            logging.WARNING,
            site=site,
            error_type=type(exc).__name__,
            error_message=_safe_error_text(exc),
            host=parsed_url.hostname or "",
            path=parsed_url.path or "",
        )

    head = f"path={ctx.get('path', parsed_url.path or '')} title={ctx.get('title', '')} notices={ctx.get('notices', [])}\n"
    total_controls = len(items)
    body = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    while items and len(head) + len(body) > _SNAPSHOT_CHARS:
        items.pop()
        body = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    if len(head) + len(body) > _SNAPSHOT_CHARS:
        head = head[: max(0, _SNAPSHOT_CHARS - len(body))]
    result = scrub_sensitive(head + body)
    stats = _snapshot_stats(result)
    truncated = len(items) < total_controls
    if not items:
        if not facts:
            facts = await _page_facts(page)
        obs.event(
            "login_snapshot_empty",
            logging.WARNING,
            site=site,
            host=parsed_url.hostname or "",
            path=parsed_url.path or "",
            reason="collector_returned_no_controls",
            primary_error=type(primary_error).__name__ if primary_error else "",
            **facts,
        )
    obs.event(
        "login_page_snapshot",
        logging.INFO,
        site=site,
        host=parsed_url.hostname or "",
        path=parsed_url.path or "",
        **stats,
        controls_total=total_controls,
        controls_without_form=sum(1 for item in items if "f" in item and item.get("f") == -1),
        snapshot_truncated=truncated,
        snapshot_chars=len(result),
        elapsed_ms=int((time.monotonic() - started) * 1000),
        collector="fallback" if primary_error else "primary",
    )
    return result


async def _ask(
    llm: Any,
    prompt: str,
    page: Any,
    *,
    site: str = "",
    page_snapshot: str | None = None,
) -> dict[str, Any] | None:
    started = time.monotonic()
    if page_snapshot is None:
        page_snapshot = await snapshot(page, site=site)
    stats = _snapshot_stats(page_snapshot)
    obs.event(
        "login_llm_context_ready",
        logging.INFO,
        site=site,
        **stats,
        snapshot_chars=len(page_snapshot),
        prompt_chars=len(prompt),
    )
    try:
        resp = await llm.complete(_SYSTEM, f"{prompt}\n\nPage snapshot:\n{page_snapshot}", max_tokens=900)
    except Exception as exc:  # noqa: BLE001
        obs.event(
            "login_llm_error",
            logging.WARNING,
            site=site,
            elapsed_ms=int((time.monotonic() - started) * 1000),
            error_type=type(exc).__name__,
        )
        raise
    raw = getattr(resp, "text", "") or ""
    answer = parse_json_object(raw)
    obs.event(
        "login_llm_response",
        logging.DEBUG if answer else logging.WARNING,
        site=site,
        elapsed_ms=int((time.monotonic() - started) * 1000),
        response_chars=len(raw),
        json_valid=bool(answer),
        response_keys=sorted(answer.keys()) if answer else [],
    )
    return answer


async def _selectors_exist(page: Any, selectors: list[str]) -> str:
    for selector in selectors:
        try:
            if await page.locator(selector).count() != 1:
                return selector
        except Exception:  # noqa: BLE001
            return selector
    return ""


async def describe_login_page(
    page: Any, llm: Any, site: str, *, origin: str = "learned", hint: str = ""
) -> LoginLearnOutcome:
    """Turn the *currently open* login page into a validated LoginPath (2 attempts)."""
    out = LoginLearnOutcome()
    started = time.monotonic()
    page_url = urlsplit(str(getattr(page, "url", "")))
    obs.event(
        "login_learn_started",
        logging.INFO,
        site=site,
        host=page_url.hostname or "",
        path=page_url.path or "",
        origin=origin,
        has_hint=bool(hint),
    )
    if await has_captcha(page):
        out.captcha, out.reason = True, "captcha"
        obs.event("login_learn_blocked", logging.WARNING, site=site, reason="captcha")
        return out
    page_snapshot = await snapshot(page, site=site)
    stats = _snapshot_stats(page_snapshot)
    obs.event("login_learn_snapshot_ready", logging.INFO, site=site, **stats)
    if stats["selector_candidates"] == 0:
        out.reason, out.transient = "snapshot_empty", True
        obs.event(
            "login_learn_failed",
            logging.WARNING,
            site=site,
            stage="snapshot",
            reason="no_unique_visible_control_selectors",
            **stats,
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )
        return out

    feedback = ""
    for attempt in (1, 2):
        try:
            answer = await _ask(
                llm,
                f"{_PAGE_PROMPT}\n{('Site note: ' + hint) if hint else ''}\n{feedback}",
                page,
                site=site,
                page_snapshot=page_snapshot if attempt == 1 else None,
            )
        except Exception as exc:  # noqa: BLE001
            out.reason, out.transient = f"llm_error:{type(exc).__name__}", True
            obs.event(
                "login_learn_failed",
                logging.ERROR,
                site=site,
                stage="llm",
                attempt=attempt,
                error_type=type(exc).__name__,
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            return out
        out.log.append(f"attempt {attempt}: {sorted((answer or {}).keys())}")
        if not answer:
            obs.event("login_learn_invalid_response", logging.WARNING, site=site, attempt=attempt)
            feedback = "Previous answer was not valid JSON. Answer with one JSON object only."
            continue
        if answer.get("blocked"):
            out.reason = f"blocked:{str(answer['blocked'])[:120]}"
            obs.event(
                "login_learn_blocked",
                logging.WARNING,
                site=site,
                attempt=attempt,
                reason=scrub_sensitive(out.reason)[:180],
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            return out
        try:
            answer.setdefault("login_path", urlsplit(str(page.url)).path or "/login")
            methods = answer.get("methods")
            if isinstance(methods, list) and len(methods) > 4:
                # LoginPath intentionally caps independently selectable methods.
                # Keep the first four model-ranked candidates instead of discarding
                # an otherwise usable login path because the model over-enumerated.
                obs.event(
                    "login_learn_methods_capped",
                    logging.WARNING,
                    site=site,
                    attempt=attempt,
                    returned_count=len(methods),
                    accepted_count=4,
                )
                answer["methods"] = methods[:4]
                methods = answer["methods"]
            if isinstance(methods, list) and methods:
                first = methods[0]
                if isinstance(first, dict):
                    answer.setdefault("phases", first.get("phases"))
                    answer.setdefault("expects_more", first.get("expects_more", False))
                    answer.setdefault("logged_in_markers", first.get("logged_in_markers", []))
                    answer.setdefault("user_note", first.get("user_note", ""))
            path = parse_login_path({**answer, "origin": origin}, site=site)
            candidates = [
                [
                    *method.phases[0].pre_clicks,
                    *(item.selector for item in method.phases[0].inputs),
                    method.phases[0].submit_selector,
                ]
                for method in path.methods
            ] or [
                [
                    *path.phases[0].pre_clicks,
                    *(item.selector for item in path.phases[0].inputs),
                    path.phases[0].submit_selector,
                ]
            ]
            valid_methods = []
            for index, selectors in enumerate(candidates):
                missing = await _selectors_exist(page, selectors)
                if missing:
                    obs.event(
                        "login_learn_selector_missing",
                        logging.WARNING,
                        site=site,
                        attempt=attempt,
                        method_index=index,
                        selector=scrub_sensitive(missing)[:120],
                    )
                if not missing:
                    if path.methods:
                        valid_methods.append(path.methods[index])
                elif not path.methods:
                    raise ValueError(
                        f"selector {missing!r} does not match exactly one visible control on the page"
                    )
            if path.methods:
                if not valid_methods:
                    raise ValueError("no login method has controls that match the page")
                path = path.model_copy(
                    update={
                        "methods": valid_methods,
                        "phases": valid_methods[0].phases,
                        "logged_in_markers": valid_methods[0].logged_in_markers,
                        "expects_more": valid_methods[0].expects_more,
                        "user_note": valid_methods[0].user_note,
                    }
                )
            out.path = path
            out.reason = "learned"
            obs.event(
                "login_learn_succeeded",
                logging.INFO,
                site=site,
                attempt=attempt,
                methods=len(path.methods) if path.methods else 1,
                phases=sum(len(method.phases) for method in path.methods)
                if path.methods
                else len(path.phases),
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            return out
        except (PlaybookError, ValueError) as exc:
            obs.event(
                "login_learn_validation_failed",
                logging.WARNING,
                site=site,
                attempt=attempt,
                error_type=type(exc).__name__,
                reason=scrub_sensitive(str(exc))[:180],
            )
            feedback = (
                f"Your previous answer was rejected: {str(exc)[:200]}. Fix it using only the snapshot. "
                "Return at most four methods. Each method must have at least one phase; each phase "
                "must contain at least one input with kind identifier, password, otp, or extra, "
                "and a visible submit_selector. Never return an empty inputs list."
            )
    out.reason = "not_understood"
    obs.event(
        "login_learn_failed",
        logging.ERROR,
        site=site,
        stage="exhausted_attempts",
        attempts=2,
        elapsed_ms=int((time.monotonic() - started) * 1000),
        reason=out.reason,
    )
    return out


async def describe_next_phase(page: Any, llm: Any, *, site: str = "") -> tuple[LoginPhase | None, bool, str]:
    """(phase, expects_more, reason) for the screen the site shows after the previous submit."""
    feedback = ""
    for attempt in (1, 2):
        try:
            prompt = f"{_NEXT_PHASE_PROMPT}\n{feedback}".rstrip()
            answer = await _ask(llm, prompt, page, site=site)
        except Exception as exc:  # noqa: BLE001
            obs.event(
                "login_next_phase_failed",
                logging.ERROR,
                site=site,
                attempt=attempt,
                stage="llm",
                error_type=type(exc).__name__,
            )
            return None, False, f"llm_error:{type(exc).__name__}"
        if not answer:
            obs.event("login_next_phase_invalid_response", logging.WARNING, site=site, attempt=attempt)
            feedback = (
                "Your previous response was not a valid JSON object. Return one JSON object only, "
                "using the exact selectors shown in the snapshot's s fields."
            )
            continue
        if answer.get("blocked"):
            reason = f"blocked:{str(answer.get('blocked'))[:120]}"
            obs.event(
                "login_next_phase_blocked",
                logging.WARNING,
                site=site,
                attempt=attempt,
                reason=scrub_sensitive(reason)[:160],
            )
            return None, False, reason
        if not isinstance(answer.get("phase"), dict):
            obs.event("login_next_phase_validation_failed", logging.WARNING, site=site, attempt=attempt)
            feedback = (
                "Your previous JSON did not contain a phase object. Return a phase with at least one input "
                "and a submit_selector, or return blocked only when no safe next step is visible."
            )
            continue
        try:
            phase = LoginPhase.model_validate(answer["phase"])
        except Exception as exc:  # noqa: BLE001
            obs.event(
                "login_next_phase_validation_failed",
                logging.WARNING,
                site=site,
                attempt=attempt,
                error_type=type(exc).__name__,
            )
            feedback = (
                "Your previous phase did not match the required schema. Use the exact field kinds, "
                "Persian labels, and exact snapshot s selectors; do not add fields."
            )
            continue
        missing = await _selectors_exist(page, [i.selector for i in phase.inputs] + [phase.submit_selector])
        if missing:
            obs.event(
                "login_next_phase_selector_missing",
                logging.WARNING,
                site=site,
                attempt=attempt,
                selector=scrub_sensitive(missing)[:120],
                match="missing_or_ambiguous",
            )
            feedback = (
                f"Your previous selector {missing!r} did not identify exactly one visible control. "
                "Re-read the current snapshot and copy only an exact selector from an item's s field. "
                "For a normal form, use controls with one shared non-negative f index; never mix forms. "
                "If no safe next input exists, return blocked."
            )
            continue
        obs.event(
            "login_next_phase_succeeded",
            logging.INFO,
            site=site,
            attempt=attempt,
            input_count=len(phase.inputs),
        )
        return phase, bool(answer.get("expects_more")), "ok"
    obs.event(
        "login_next_phase_failed",
        logging.ERROR,
        site=site,
        stage="exhausted_attempts",
        attempts=2,
        reason="not_understood",
    )
    return None, False, "not_understood"



_METHOD_CATALOG_PROMPT = """Inspect this marketplace login page and identify every distinct login method that is visibly offered.
This is a DISCOVERY ONLY step: do not analyze input fields, password fields, OTP phases, or submit controls.
Use only visible tabs/buttons/links and visible text in the supplied page snapshot. Do not infer hidden or undocumented methods.
Return at most four methods. Each method must have:
- id: short stable ASCII id (password, sms, email, etc.)
- label: concise natural Persian option label
- description: short Persian explanation based only on visible evidence
- trigger_selector: exact selector copied from an observed snapshot item's s field when a visible tab/button/link must be clicked to activate the method; use an empty string only for the login form already displayed when this page opened.
Choose the simplest supported same-site method as recommended_method_id. Do not recommend external OAuth/identity-provider flows, CAPTCHA-dependent flows, or any method that would require bypassing access controls. Omit methods that cannot be safely selected from visible same-site controls.
Put the recommended method first in the methods array. Give a short Persian recommendation_reason based on observed steps only.
Answer with one JSON object:
{"login_path":"/same-host/path","methods":[{"id":"password","label":"ورود با رمز عبور","description":"...","trigger_selector":""},{"id":"sms","label":"ورود با کد پیامکی","description":"...","trigger_selector":"<exact snapshot s>"}],"recommended_method_id":"password","recommendation_reason":"..."}
If no safe login method can be identified, answer {"blocked":"short reason"}.
Never invent selectors, methods, fields, or claims about security."""


_SELECTED_METHOD_PROMPT = """The user selected one specific login method from the site's previously discovered method catalogue.
Now analyze ONLY the currently selected method in detail and describe its complete visible login form.
Use exact controls from the current snapshot. Every selected input and submit control must use an exact non-empty snapshot item s selector.
For a normal HTML form, all inputs and the submit control must share the same non-negative f form index. A JavaScript-driven screen may use f=-1 controls.
Each input must use kind identifier|password|otp|extra and a natural Persian label. Never copy or infer any field value.
Return one JSON object:
{"phases":[{"pre_clicks":[],"inputs":[{"kind":"identifier","label":"ایمیل یا شماره موبایل","selector":"<exact s>"}],"submit_selector":"<exact s>"}],"expects_more":false,"logged_in_markers":["<site-specific text visible only after successful login>"],"user_note":"<short Persian instruction>"}
Each phase needs at least one real input and one visible submit control. Use at most three phases and four inputs per phase.
If a later phase is not visible yet, return only the current phase and set expects_more=true when appropriate; it will be analyzed after the user submits the current screen.
Do not describe alternative login methods in this response. Never bypass CAPTCHA, MFA, OAuth, rate limits, or external identity providers.
If this selected method is not present or cannot be described safely, answer {"blocked":"short reason"}."""


async def discover_login_methods(
    page: Any, llm: Any, site: str
) -> LoginMethodCatalog | None:
    """Discover and rank the visible site-wide login choices without learning form paths."""
    page_url = urlsplit(str(getattr(page, "url", "") or ""))
    if await has_captcha(page):
        obs.event("login_method_catalog_blocked", logging.WARNING, site=site, reason="captcha")
        return None
    page_snapshot = await snapshot(page, site=site)
    stats = _snapshot_stats(page_snapshot)
    if stats["selector_candidates"] == 0:
        obs.event("login_method_catalog_failed", logging.WARNING, site=site, reason="snapshot_empty")
        return None
    feedback = ""
    for attempt in (1, 2):
        try:
            answer = await _ask(
                llm,
                f"{_METHOD_CATALOG_PROMPT}\n{feedback}".rstrip(),
                page,
                site=site,
                page_snapshot=page_snapshot if attempt == 1 else None,
            )
        except Exception as exc:  # noqa: BLE001
            obs.event(
                "login_method_catalog_failed",
                logging.WARNING,
                site=site,
                attempt=attempt,
                error_type=type(exc).__name__,
            )
            return None
        if not answer:
            feedback = "Return one valid JSON object only, with a methods array and recommended_method_id."
            continue
        if answer.get("blocked"):
            obs.event(
                "login_method_catalog_blocked",
                logging.WARNING,
                site=site,
                reason="model_blocked",
            )
            return None
        try:
            answer.setdefault("login_path", page_url.path or "/login")
            methods = answer.get("methods")
            if isinstance(methods, list) and len(methods) > 4:
                obs.event(
                    "login_method_catalog_capped",
                    logging.WARNING,
                    site=site,
                    returned_count=len(methods),
                    accepted_count=4,
                )
                answer["methods"] = methods[:4]
            catalog = parse_login_catalog({**answer, "site": site}, site=site)
            valid = []
            for method in catalog.methods:
                if method.trigger_selector:
                    missing = await _selectors_exist(page, [method.trigger_selector])
                    if missing:
                        obs.event(
                            "login_method_catalog_selector_missing",
                            logging.WARNING,
                            site=site,
                            method_id=method.id,
                        )
                        continue
                valid.append(method)
            if not valid:
                raise ValueError("no methods have safe visible selection controls")
            recommended = catalog.recommended_method_id
            if recommended not in {item.id for item in valid}:
                recommended = valid[0].id
            preferred = next(item for item in valid if item.id == recommended)
            catalog = LoginMethodCatalog(
                site=catalog.site,
                login_path=catalog.login_path,
                methods=[preferred, *(item for item in valid if item.id != recommended)],
                recommended_method_id=recommended,
                recommendation_reason=catalog.recommendation_reason,
                created_at=catalog.created_at,
            )
            obs.event(
                "login_method_catalog_succeeded",
                logging.INFO,
                site=site,
                method_count=len(catalog.methods),
                recommended_method_id=catalog.recommended_method_id,
            )
            return catalog
        except Exception as exc:  # noqa: BLE001
            obs.event(
                "login_method_catalog_validation_failed",
                logging.WARNING,
                site=site,
                attempt=attempt,
                error_type=type(exc).__name__,
            )
            feedback = (
                "Your prior catalogue was invalid. Return one to four methods, unique ids, a "
                "recommended_method_id that exactly matches one id, and only exact visible s selectors. "
                "Do not include phases or input fields."
            )
    obs.event("login_method_catalog_failed", logging.ERROR, site=site, reason="not_understood")
    return None


async def describe_selected_login_method(
    page: Any,
    llm: Any,
    site: str,
    method: LoginMethodSummary,
) -> LoginLearnOutcome:
    """Learn the selected method's detailed path only; the caller saves it after proven login."""
    out = LoginLearnOutcome()
    page_url = urlsplit(str(getattr(page, "url", "") or ""))
    if await has_captcha(page):
        out.captcha, out.reason = True, "captcha"
        return out
    feedback = ""
    for attempt in (1, 2):
        prompt = (
            f"{_SELECTED_METHOD_PROMPT}\n"
            f"Selected method id: {method.id}\n"
            f"Selected method label: {method.label}\n"
            f"Observed description: {method.description}\n"
            f"{feedback}"
        )
        try:
            answer = await _ask(llm, prompt, page, site=site)
        except Exception as exc:  # noqa: BLE001
            out.reason, out.transient = f"llm_error:{type(exc).__name__}", True
            return out
        if not answer:
            feedback = "Return one valid JSON object only. Include a non-empty phases array."
            continue
        if answer.get("blocked"):
            out.reason = f"blocked:{str(answer['blocked'])[:100]}"
            return out
        try:
            raw_phases = answer.get("phases")
            if not isinstance(raw_phases, list) or not raw_phases:
                raise ValueError("selected method has no phases")
            if len(raw_phases) > 3:
                raw_phases = raw_phases[:3]
            phases = [LoginPhase.model_validate(item) for item in raw_phases]
            selectors = [
                selector
                for phase in phases
                for selector in (
                    *phase.pre_clicks,
                    *(item.selector for item in phase.inputs),
                    phase.submit_selector,
                )
            ]
            missing = await _selectors_exist(page, selectors)
            if missing:
                raise ValueError("a selected method selector is missing or ambiguous")
            option = LoginMethodOption(
                id=method.id,
                label=method.label,
                description=method.description,
                phases=phases,
                logged_in_markers=answer.get("logged_in_markers") or [],
                user_note=str(answer.get("user_note") or ""),
                expects_more=bool(answer.get("expects_more", False)),
            )
            path = parse_login_path(
                {
                    "site": site,
                    "login_path": page_url.path or "/login",
                    "phases": [phase.model_dump(mode="json") for phase in phases],
                    "methods": [option.model_dump(mode="json")],
                    "active_method_id": method.id,
                    "logged_in_markers": option.logged_in_markers,
                    "user_note": option.user_note,
                    "expects_more": option.expects_more,
                    "origin": "learned",
                },
                site=site,
            )
            out.path, out.reason = path, "selected_method_learned"
            obs.event(
                "login_selected_method_learned",
                logging.INFO,
                site=site,
                method_id=method.id,
                phase_count=len(phases),
                attempt=attempt,
            )
            return out
        except Exception as exc:  # noqa: BLE001
            obs.event(
                "login_selected_method_validation_failed",
                logging.WARNING,
                site=site,
                method_id=method.id,
                attempt=attempt,
                error_type=type(exc).__name__,
            )
            feedback = (
                "The previous path failed validation. Return one to three phases, each with at least "
                "one input and an exact visible submit_selector. Copy only selectors from snapshot s fields."
            )
    out.reason = "not_understood"
    return out
