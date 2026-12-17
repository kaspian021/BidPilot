"""Submit a proposal on a JavaScript page whose form only exists after a click.

Ponisha is a Next.js app: the project page HTML has no ``<form>`` at all. The
«ارسال پیشنهاد» control opens a modal, and only then the amount / delivery-days
/ text fields exist. Waiting for a static ``<form>`` therefore never worked and
every attempt ended as ``[BID][FORM-NOT-FOUND]``.

This module runs the real flow in one browser session:

1. open the project URL;
2. find the single «ارسال پیشنهاد» trigger on the WHOLE page (not only inside
   the project detail container) and click it;
3. wait for the modal and mark its amount / days / text / submit controls with
   temporary ``data-bidpilot-field`` attributes;
4. fill the fields and, in a real run only, click the submit button once.

It never retries the submit click: a second click could create a second bid.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from ..models import SubmissionResult, SubmissionStatus
from . import browser_submit as bs
from . import html_parser as parser

log = logging.getLogger(__name__)

_MODAL_WAIT_S = 15.0
_CONFIRM_WAIT_S = 12.0
_PAGE_DIAGNOSTICS_JS = """
() => {
  const dialogs = __DIALOGS__;
  const vis = (el) => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const text = (el) => (el.innerText || el.value || el.textContent || '').replace(/\\s+/g, ' ').trim();
  const pick = (sel, n) => Array.from(document.querySelectorAll(sel)).filter(vis).slice(0, n).map(text).filter(Boolean);
  const dialogNodes = dialogs.length ? Array.from(document.querySelectorAll(dialogs.join(','))).filter(vis) : [];
  const trigger = document.querySelector('[data-bidpilot-trigger]');
  let near = '';
  if (trigger) {
    let node = trigger;
    for (let i = 0; i < 3 && node.parentElement; i += 1) node = node.parentElement;
    near = text(node).slice(0, 300);
  }
  return {url: location.pathname, dialogs: dialogNodes.length,
    trigger_found: !!trigger, near_trigger: near,
    forms: document.querySelectorAll('form').length,
    textareas: document.querySelectorAll('textarea').length,
    inputs: document.querySelectorAll('input').length,
    buttons: pick('button,[role=button],input[type=submit]', 15),
    links: pick('a[href]', 15)};
}
"""

#: used only when the site profile names no dialog container
_DEFAULT_DIALOG_SELECTORS = ("[role='dialog']", "[role='alertdialog']", "dialog[open]")

_TRIGGER_JS = """
() => {
  const wanted = __WANTED__, deny = __DENY__, terms = __TERMS__;
  const vis = (el) => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const text = (el) => (el.innerText || el.value || el.textContent || '').replace(/\\s+/g, ' ').trim();
  const has = (list, value) => list.some((item) => item && value.indexOf(item) >= 0);
  document.querySelectorAll('[data-bidpilot-trigger]').forEach((el) => el.removeAttribute('data-bidpilot-trigger'));
  const nodes = Array.from(document.querySelectorAll('button,[role=button],a,input[type=submit],input[type=button]')).filter(vis);
  let hit = nodes.find((el) => has(wanted, text(el)) && !has(deny, text(el)));
  let kind = 'text';
  if (!hit) {
    hit = nodes.find((el) => {
      const label = text(el);
      const href = el.getAttribute('href') || '';
      return !has(deny, label) && (has(terms, href.toLowerCase()) || has(terms, label.toLowerCase()));
    });
    kind = hit ? 'link' : '';
  }
  if (!hit) return {found: false};
  hit.setAttribute('data-bidpilot-trigger', 'open');
  return {found: true, kind: kind, label: text(hit), href: hit.getAttribute('href') || ''};
}
"""

_FIELDS_JS = """
() => {
  const amountNames = __AMOUNT__, daysNames = __DAYS__, descNames = __DESC__;
  const payments = __PAYMENTS__, submitLabels = __SUBMIT__, cancelLabels = __CANCEL__;
  const featuredLabels = __FEATURED__, milestoneLabels = __MILESTONE__;
  const vis = (el) => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const dialogSelectors = __DIALOGS__;
  const roots = Array.from(document.querySelectorAll(
      dialogSelectors.concat(['[class*=modal],[class*=Modal],[class*=drawer],[class*=Drawer]'])
        .join(','))).filter(vis);
  const scope = roots.length ? roots : [document.body];
  const within = (el) => scope.some((root) => root.contains(el));
  document.querySelectorAll('[data-bidpilot-field]').forEach((el) => el.removeAttribute('data-bidpilot-field'));
  const text = (el) => (el.innerText || el.value || el.textContent || '').replace(/\\s+/g, ' ').trim();
  const ident = (el) => [el.getAttribute('name'), el.getAttribute('id'), el.getAttribute('placeholder'),
      el.getAttribute('aria-label'), el.getAttribute('data-testid')].join(' ').toLowerCase();
  const has = (list, value) => list.some((item) => item && value.indexOf(item) >= 0);
  const found = {amount: false, days: false, description: false, submit: false,
    payments: 0, names: [], dialogs: roots.length};
  const controls = Array.from(document.querySelectorAll('input,textarea,select,[contenteditable="true"],[contenteditable=""]'))
      .filter((el) => vis(el) && within(el));
  for (const el of controls) {
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || 'text').toLowerCase();
    if (tag === 'input' && ['hidden', 'password', 'file', 'checkbox', 'radio', 'submit'].includes(type)) continue;
    const name = (el.getAttribute('name') || '').toLowerCase();
    const key = ident(el);
    if (has(payments, name)) { found.payments += 1; found.names.push(name); continue; }
    if (!found.amount && has(amountNames, name)) {
      el.setAttribute('data-bidpilot-field', 'amount'); found.amount = true; found.names.push(name); continue;
    }
    if (!found.days && has(daysNames, name)) {
      el.setAttribute('data-bidpilot-field', 'days'); found.days = true; found.names.push(name); continue;
    }
    if (!found.description && has(descNames, name) && (tag === 'textarea' || el.isContentEditable)) {
      el.setAttribute('data-bidpilot-field', 'description'); found.description = true;
      found.names.push(name); continue;
    }
    if (!found.amount && (type === 'number' || /(amount|price|budget|offer|total)/.test(key))) {
      el.setAttribute('data-bidpilot-field', 'amount'); found.amount = true; continue;
    }
    if (!found.days && /(day|delivery|duration|deadline)/.test(key)) {
      el.setAttribute('data-bidpilot-field', 'days'); found.days = true; continue;
    }
    if (!found.description && (tag === 'textarea' || el.isContentEditable)) {
      el.setAttribute('data-bidpilot-field', 'description'); found.description = true;
    }
  }
  if (!found.description) {
    const frame = Array.from(document.querySelectorAll('iframe')).filter((el) => vis(el) && within(el))[0];
    if (frame) { frame.setAttribute('data-bidpilot-field', 'description-iframe'); found.description = 'iframe'; }
  }
  const buttons = Array.from(document.querySelectorAll('button,[role=button],input[type=submit]'))
      .filter((el) => vis(el) && within(el));
  const submit = buttons.filter((el) => has(submitLabels, text(el)) && !has(cancelLabels, text(el)));
  if (submit.length) { submit[submit.length - 1].setAttribute('data-bidpilot-field', 'submit'); found.submit = true; }
  const cancels = buttons.filter((el) => has(cancelLabels, text(el)));
  if (cancels.length) { cancels[cancels.length - 1].setAttribute('data-bidpilot-field', 'cancel'); found.cancel = true; }
  const featured = Array.from(document.querySelectorAll('input[type=checkbox]'))
      .filter((el) => vis(el) && within(el) && (
        has(featuredLabels, text(el)) || has(featuredLabels, el.getAttribute('aria-label') || '')
        || (el.parentElement ? has(featuredLabels, el.parentElement.innerText || '') : false)))[0];
  if (featured) { featured.setAttribute('data-bidpilot-field', 'featured'); found.featured = true; }
  const milestone = buttons.filter((el) => has(milestoneLabels, text(el)))[0];
  if (milestone) { milestone.setAttribute('data-bidpilot-field', 'milestone'); found.milestone = true; }
  return found;
}
"""


def _json_list(values) -> str:
    return json.dumps([str(value) for value in (values or []) if str(value)], ensure_ascii=False)


def _trigger_js(spec: dict[str, Any]) -> str:
    return (
        _TRIGGER_JS.replace("__WANTED__", _json_list(spec.get("trigger_labels")))
        .replace("__DENY__", _json_list(spec.get("trigger_deny_labels")))
        .replace("__TERMS__", _json_list(spec.get("trigger_href_terms")))
    )


def _fields_js(spec: dict[str, Any]) -> str:
    replacements = {
        "__AMOUNT__": _json_list(spec.get("amount_names")),
        "__DAYS__": _json_list(spec.get("days_names")),
        "__DESC__": _json_list(spec.get("description_names")),
        "__PAYMENTS__": _json_list(spec.get("payment_prefixes")),
        "__SUBMIT__": _json_list(spec.get("submit_labels")),
        "__CANCEL__": _json_list(spec.get("cancel_labels")),
        "__FEATURED__": _json_list(spec.get("featured_labels")),
        "__MILESTONE__": _json_list(spec.get("milestone_labels")),
        "__DIALOGS__": _json_list(spec.get("dialog_selectors") or _DEFAULT_DIALOG_SELECTORS),
    }
    text = _FIELDS_JS
    for token, value in replacements.items():
        text = text.replace(token, value)
    return text


_ALERT_WORDS = ("captcha", "cloudflare", "access denied", "just a moment")


def _result(
    ok: bool | None,
    message: str,
    *,
    path_problem: bool = False,
    dry: bool = False,
    url: str = "",
    **extra: Any,
) -> SubmissionResult:
    status = (
        SubmissionStatus.DRY_RUN
        if dry and ok
        else SubmissionStatus.SUBMITTED
        if ok
        else SubmissionStatus.FAILED
    )
    debug = {
        "engine": "proposal_modal",
        "path_problem": path_problem,
        **({"page_path": url} if url else {}),
        **extra,
    }
    return SubmissionResult(status=status, message=message, payload_debug=debug)


async def _mark_fields(page: Any, spec: dict[str, Any]) -> dict[str, Any]:
    try:
        marked = await page.evaluate(_fields_js(spec))
    except Exception:  # noqa: BLE001 - navigation between polls
        return {}
    return marked if isinstance(marked, dict) else {}


async def _mark_trigger(page: Any, spec: dict[str, Any]) -> dict[str, Any]:
    try:
        marked = await page.evaluate(_trigger_js(spec))
    except Exception:  # noqa: BLE001 - hydration between polls
        return {}
    return marked if isinstance(marked, dict) else {}


async def _open_proposal_ui(page: Any, spec: dict[str, Any]) -> tuple[str, str]:
    """Click the single «ارسال پیشنهاد» control; return ``(kind, label)``.

    ``("", "")`` means the page has no such control. A link to a proposal page
    counts too, but the button «ثبت پیشنهاد» never does: that one submits.
    """
    marked = await _mark_trigger(page, spec)
    if not marked.get("found"):
        return "", ""
    locator = page.locator("[data-bidpilot-trigger='open']").first
    await locator.wait_for(state="visible", timeout=8_000)
    await locator.click(timeout=bs._STEP_TIMEOUT_MS)
    return str(marked.get("kind") or "text"), str(marked.get("label") or "")


async def _page_diagnostics(page: Any, spec: dict[str, Any] | None = None) -> dict[str, Any]:
    script = _PAGE_DIAGNOSTICS_JS.replace(
        "__DIALOGS__",
        _json_list((spec or {}).get("dialog_selectors") or _DEFAULT_DIALOG_SELECTORS),
    )
    try:
        detail = await page.evaluate(script)
    except Exception:  # noqa: BLE001
        return {}
    return detail if isinstance(detail, dict) else {}


def _looks_like_login(url: str, spec: dict[str, Any] | None = None) -> bool:
    path = _path(url).casefold()
    markers = (spec or {}).get("login_paths") or ["/login", "/signin"]
    return any(str(marker).casefold() in path for marker in markers)


async def _wait_for_modal(
    page: Any, spec: dict[str, Any], timeout_s: float = _MODAL_WAIT_S
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    marked: dict[str, Any] = {}
    while time.monotonic() < deadline:
        marked = await _mark_fields(page, spec)
        if marked.get("amount") and marked.get("description") and marked.get("submit"):
            return marked
        await asyncio.sleep(0.5)
    return marked


async def _fill_field(page: Any, selector: str, name: str, value: str) -> None:
    control = page.locator(selector).first
    await control.wait_for(state="visible", timeout=bs._STEP_TIMEOUT_MS * 2)
    if name == "description":
        await bs._human_fill_message(page, page, control, value)
    else:
        await bs._human_fill_input(page, control, name, value)


async def submit_proposal_modal(
    *,
    source_name: str,
    page_url: str,
    base_url: str,
    cookies: Any,
    storage_state: dict[str, Any] | None = None,
    browser_auth: dict[str, Any] | None = None,
    project_id: str,
    amount: int,
    days: int | None,
    description: str,
    user_agent: str = "",
    bid_cfg: dict[str, Any] | None = None,
    auth_cfg: dict[str, Any] | None = None,
    dry_run: bool = False,
    featured: bool = False,
    milestones: bool = False,
    form_spec: dict[str, Any] | None = None,
    proposal_state: Any = None,
    session_state: Any = None,
    title_cleaner: Any = None,
) -> SubmissionResult:
    """Open the proposal modal, fill it, and (real run only) submit exactly once.

    Every label and field name comes from ``form_spec``, i.e. from the site
    profile. This module only drives the browser.
    """
    spec = dict(form_spec or {})
    bid_cfg = bid_cfg or {}
    auth_cfg = auth_cfg or {}
    debug: dict[str, Any] = {"source": source_name, "project_id": str(project_id)}
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return bs._failure(
            "افزونهٔ مرورگر نصب نیست؛ فرم پیشنهاد (پنجرهٔ بازشو) باز نشد.",
            pause_source=False,
            debug={**debug, "path_problem": True},
        )

    success_texts = [str(t) for t in (bid_cfg.get("success_text_contains") or []) if str(t).strip()]
    started = time.monotonic()
    clicked = False
    async with bs.browser_slot():
        try:
            async with async_playwright() as playwright:
                browser = await bs.launch_browser(playwright)
                if browser is None:
                    return bs._failure(
                        "مرورگر در دسترس نیست؛ پیشنهاد ثبت نشد.",
                        pause_source=False,
                        debug={**debug, "transient": True},
                    )
                try:
                    options: dict[str, Any] = {"locale": "fa-IR"}
                    if user_agent.strip():
                        options["user_agent"] = user_agent.strip()
                    context = await bs.new_site_context(
                        browser, options, cookies, base_url, storage_state, browser_auth
                    )
                    log.info(
                        "[BID][SESSION] source=%s id=%s context=%s",
                        source_name,
                        project_id,
                        "saved_browser_state" if storage_state else "cookie_jar",
                    )
                    await bs._block_page_noise(context)
                    page = await context.new_page()
                    page.set_default_timeout(12_000)
                    nav = await page.goto(page_url, wait_until="commit", timeout=30_000)
                    await bs._settle_page(page)
                    if nav is not None and nav.status >= 400:
                        return _result(
                            False,
                            f"صفحهٔ پروژه باز نشد (HTTP {nav.status}).",
                            url=_path(page_url),
                            transient=True,
                        )
                    if bs._origin(str(page.url)) != bs._origin(base_url):
                        return _result(False, "صفحه به دامنهٔ دیگری هدایت شد؛ متوقف شد.", url=_path(page_url))

                    snippet, daily = await bs._site_limit(page)
                    if snippet:
                        return bs._limit_result(snippet, daily, {**debug, "limit": True})

                    html = await page.content()
                    auth = _auth_state(session_state, html, auth_cfg)
                    _log_auth(source_name, project_id, auth, where="load")
                    if auth.get("state") == "logged_out":
                        # The saved cookies already reach this page. Reload once
                        # to rule out a stale guest redirect, then stop: no
                        # trigger, no playbook, on a page that cannot have a form.
                        try:
                            await page.reload(wait_until="commit", timeout=30_000)
                            await bs._settle_page(page)
                            html = await page.content()
                            auth = _auth_state(session_state, html, auth_cfg)
                            _log_auth(source_name, project_id, auth, where="reload")
                        except Exception as exc:  # noqa: BLE001 - reload is a courtesy
                            log.warning(
                                "[BID][AUTH] source=%s id=%s reload_failed=%s",
                                source_name,
                                project_id,
                                type(exc).__name__,
                            )
                        if auth.get("state") == "logged_out":
                            return _logged_out_result(
                                source_name,
                                project_id,
                                auth,
                                url=_path(str(page.url)),
                            )
                    trigger_kind, label = await _open_proposal_ui(page, spec)
                    if not trigger_kind:
                        # The Next.js shell may hydrate the button after load.
                        await asyncio.sleep(1.5)
                        await bs._settle_page(page)
                        html = await page.content()
                        trigger_kind, label = await _open_proposal_ui(page, spec)
                    await bs._settle_page(page)
                    if _looks_like_login(str(page.url), spec):
                        log.warning(
                            "[BID][LOGIN-GATED] source=%s id=%s trigger=%r path=%s",
                            source_name,
                            project_id,
                            trigger_kind or label,
                            _path(str(page.url)),
                        )
                        return _result(
                            False,
                            "دکمهٔ «ارسال پیشنهاد» به صفحهٔ ورود رفت؛ نشست یا توکن این حساب معتبر نیست. "
                            "یک‌بار در «/market» دوباره وارد شو.",
                            reason_code="login_required",
                            trigger=trigger_kind or label,
                            url=_path(str(page.url)),
                        )
                    if not trigger_kind and parser.find_proposal_login_link(html, str(page.url)):
                        # No trigger because the page is logged out, not because
                        # the project refuses proposals: say which one it is.
                        log.warning(
                            "[BID][LOGIN-GATED] source=%s id=%s trigger=none path=%s",
                            source_name,
                            project_id,
                            _path(str(page.url)),
                        )
                        return _result(
                            False,
                            "دکمهٔ «ارسال پیشنهاد» در حالت مهمان صفحه‌ی ورود را نشان می‌دهد؛ "
                            "نشست یا توکن این حساب معتبر نیست. یک‌بار در «/market» دوباره وارد شو.",
                            reason_code="login_required",
                            url=_path(str(page.url)),
                        )
                    if not trigger_kind:
                        auth = _auth_state(session_state, html, auth_cfg)
                        _log_auth(source_name, project_id, auth, where="no_trigger")
                        if auth.get("state") == "logged_out":
                            return _logged_out_result(
                                source_name,
                                project_id,
                                auth,
                                url=_path(str(page.url)),
                            )
                        availability = (
                            proposal_state(html, {})
                            if callable(proposal_state)
                            else {"available": None, "state": "unknown", "reason": ""}
                        )
                        diagnostics = await _page_diagnostics(page, spec)
                        log.warning(
                            "[BID][FORM-NOT-OPENED] source=%s id=%s trigger=none state=%s title=%r "
                            "url=%s dialogs=%s forms=%s textareas=%s inputs=%s buttons=%r links=%r",
                            source_name,
                            project_id,
                            availability.get("state"),
                            (await _page_title(page, title_cleaner))[:80],
                            diagnostics.get("url"),
                            diagnostics.get("dialogs"),
                            diagnostics.get("forms"),
                            diagnostics.get("textareas"),
                            diagnostics.get("inputs"),
                            diagnostics.get("buttons"),
                            diagnostics.get("links"),
                        )
                        reason = availability.get("reason") or (
                            "دکمهٔ «ارسال پیشنهاد» در صفحهٔ پروژه پیدا نشد؛ فرم پیشنهاد باز نشد."
                        )
                        return _result(
                            False,
                            reason,
                            path_problem=availability.get("state") == "unknown",
                            reason_code="proposal_trigger_not_found",
                            state=availability.get("state"),
                            page=diagnostics,
                            url=_path(page_url),
                            closed=availability.get("available") is False,
                        )
                    url_before = _path(str(page.url))
                    marked = await _wait_for_modal(page, spec)
                    if not marked.get("amount"):
                        # The form is drawn by JavaScript: a fetched HTML snapshot
                        # can never hold it, and the click may have done nothing.
                        # A trigger on a guest page is not proof the form opens
                        # either, so ask the site for session evidence first.
                        html = await page.content()
                        auth = _auth_state(session_state, html, auth_cfg)
                        _log_auth(source_name, project_id, auth, where="after_click")
                        if auth.get("state") == "logged_out":
                            return _logged_out_result(
                                source_name,
                                project_id,
                                auth,
                                trigger=trigger_kind,
                                url=_path(str(page.url)),
                            )
                        diagnostics = await _page_diagnostics(page, spec)
                        log.warning(
                            "[BID][FORM-NOT-OPENED] source=%s id=%s trigger=%s label=%r "
                            "url_before=%s url_after=%s dialogs=%s trigger_found=%s "
                            "forms=%s textareas=%s inputs=%s near=%r buttons=%r",
                            source_name,
                            project_id,
                            trigger_kind,
                            label[:60],
                            url_before,
                            diagnostics.get("url"),
                            diagnostics.get("dialogs"),
                            diagnostics.get("trigger_found"),
                            diagnostics.get("forms"),
                            diagnostics.get("textareas"),
                            diagnostics.get("inputs"),
                            str(diagnostics.get("near_trigger") or "")[:200],
                            diagnostics.get("buttons"),
                        )
                        return _result(
                            False,
                            "بعد از کلیک «ارسال پیشنهاد» پنجرهٔ فرم در صفحه باز نشد "
                            "(فرم را جاوااسکریپت می‌سازد)؛ نتیجهٔ کلیک و متن نزدیک دکمه "
                            "در لاگ [BID][FORM-NOT-OPENED] ثبت شد.",
                            path_problem=False,
                            reason_code="form_not_opened",
                            trigger=trigger_kind,
                            label=label[:60],
                            url=url_before,
                            url_after=diagnostics.get("url"),
                            dialogs=diagnostics.get("dialogs"),
                            near_trigger=str(diagnostics.get("near_trigger") or "")[:300],
                            page=diagnostics,
                            marked=marked,
                        )
                    log.info(
                        "[BID][FORM-OPEN] source=%s id=%s trigger=%s label=%r dialog=open "
                        "fields=%r payments=%s url=%s",
                        source_name,
                        project_id,
                        trigger_kind,
                        label[:60],
                        marked.get("names"),
                        marked.get("payments"),
                        _path(str(page.url)),
                    )
                    if not (marked.get("description") and marked.get("submit")):
                        # The dialog IS open (the amount field is in it); only the
                        # names of the other controls changed.
                        diagnostics = await _page_diagnostics(page, spec)
                        log.warning(
                            "[BID][FORM-FIELDS-MISSING] source=%s id=%s trigger=%s marked=%r "
                            "url=%s forms=%s textareas=%s inputs=%s buttons=%r links=%r",
                            source_name,
                            project_id,
                            trigger_kind,
                            marked,
                            diagnostics.get("url"),
                            diagnostics.get("forms"),
                            diagnostics.get("textareas"),
                            diagnostics.get("inputs"),
                            diagnostics.get("buttons"),
                            diagnostics.get("links"),
                        )
                        return _result(
                            False,
                            "بعد از کلیک «ارسال پیشنهاد» فیلدهای مبلغ/متن پیدا نشد؛ "
                            "نام دکمه‌ها و لینک‌های صفحه در لاگ [BID][FORM-FIELDS-MISSING] ثبت شد.",
                            path_problem=True,
                            reason_code="proposal_form_fields_missing",
                            marked=marked,
                            trigger=trigger_kind,
                            page=diagnostics,
                            url=_path(page_url),
                        )
                    log.info(
                        "[BID][FORM-FIELDS] source=%s id=%s fields=%r payments=%s",
                        source_name,
                        project_id,
                        marked.get("names"),
                        marked.get("payments"),
                    )

                    await _fill_field(page, "[data-bidpilot-field='amount']", "amount", str(int(amount)))
                    if days not in (None, "") and marked.get("days"):
                        try:
                            await _fill_field(page, "[data-bidpilot-field='days']", "days", str(int(days)))
                        except Exception as exc:  # noqa: BLE001 - an optional field
                            log.warning(
                                "[BID][MODAL-FILL] source=%s id=%s field=days error_type=%s",
                                source_name,
                                project_id,
                                type(exc).__name__,
                            )
                    if marked.get("description") == "iframe":
                        await _fill_iframe(page, description)
                    else:
                        await _fill_field(
                            page, "[data-bidpilot-field='description']", "description", description
                        )

                    # Featured bid stays OFF unless the config allowed it; it
                    # spends proposal credits. Milestones stay off by default.
                    featured_applied = False
                    if featured and marked.get("featured"):
                        try:
                            box = page.locator("[data-bidpilot-field='featured']").first
                            if not await box.is_checked():
                                await box.check(timeout=bs._STEP_TIMEOUT_MS)
                            featured_applied = True
                        except Exception as exc:  # noqa: BLE001 - optional control
                            log.warning(
                                "[BID][FEATURED] source=%s id=%s outcome=not_applied error_type=%s",
                                source_name,
                                project_id,
                                type(exc).__name__,
                            )
                    if milestones and marked.get("milestone"):
                        try:
                            await page.locator("[data-bidpilot-field='milestone']").first.click(
                                timeout=bs._STEP_TIMEOUT_MS
                            )
                        except Exception as exc:  # noqa: BLE001 - optional control
                            log.warning(
                                "[BID][MILESTONE] source=%s id=%s outcome=not_applied error_type=%s",
                                source_name,
                                project_id,
                                type(exc).__name__,
                            )

                    log.info(
                        "[BID][FORM-VALUES] source=%s id=%s amount=%s days=%s text_chars=%s "
                        "featured=%s milestones=%s",
                        source_name,
                        project_id,
                        int(amount),
                        days,
                        len(description or ""),
                        featured_applied,
                        bool(milestones),
                    )

                    submit = page.locator("[data-bidpilot-field='submit']").first
                    await submit.wait_for(state="visible", timeout=8_000)
                    if not await submit.is_enabled():
                        return _result(
                            False,
                            "دکمهٔ ثبت پیشنهاد در پنجرهٔ بازشو غیرفعال است؛ پیشنهادی ثبت نشد.",
                            path_problem=True,
                            url=_path(page_url),
                        )
                    if dry_run:
                        # Dry run: fill everything, then close the modal with
                        # «لغو». The submit button is never clicked.
                        cancelled = False
                        if marked.get("cancel"):
                            try:
                                await page.locator("[data-bidpilot-field='cancel']").first.click(
                                    timeout=bs._STEP_TIMEOUT_MS
                                )
                                cancelled = True
                            except Exception as exc:  # noqa: BLE001
                                log.warning(
                                    "[BID][DRY-RUN] source=%s id=%s cancel_failed=%s",
                                    source_name,
                                    project_id,
                                    type(exc).__name__,
                                )
                        log.info(
                            "[BID][DRY-RUN] source=%s id=%s amount=%s days=%s text_chars=%s "
                            "featured=%s cancelled=%s submitted=false",
                            source_name,
                            project_id,
                            int(amount),
                            days,
                            len(description or ""),
                            featured_applied,
                            cancelled,
                        )
                        return _result(
                            True,
                            "پنجرهٔ فرم پیشنهاد باز شد و فیلدها پر شدند (بدون ارسال)"
                            + ("؛ فرم با «لغو» بسته شد." if cancelled else "."),
                            dry=True,
                            amount=int(amount),
                            days=days,
                            text_chars=len(description or ""),
                            featured=featured_applied,
                            cancelled=cancelled,
                            trigger=trigger_kind,
                            url=_path(page_url),
                        )

                    notices_before = set(
                        str(n).strip() for n in await bs._visible_notices(page) if str(n).strip()
                    )
                    clicked = True
                    await submit.click(timeout=bs._STEP_TIMEOUT_MS)  # one click, never retried
                    confirmation = await _confirmed(page, notices_before, success_texts)
                    if confirmation:
                        log.info(
                            "[BID][MODAL-SUBMITTED] source=%s id=%s confirmed_by=%s ms=%s",
                            source_name,
                            project_id,
                            confirmation,
                            int((time.monotonic() - started) * 1000),
                        )
                        return _result(
                            True,
                            "پیشنهاد از پنجرهٔ بازشوی صفحه ثبت شد.",
                            dry=False,
                            confirmed_by=confirmation,
                            trigger=trigger_kind,
                            ms=int((time.monotonic() - started) * 1000),
                            url=_path(page_url),
                        )
                    notices = [str(n)[:200] for n in (await bs._visible_notices(page))[:4]]
                    return _result(
                        False,
                        "ثبت پیشنهاد تأیید نشد"
                        + (f": «{notices[0]}»" if notices else "؛ نشانهٔ موفقیت دیده نشد."),
                        path_problem=not notices,
                        site_notices=notices,
                        submitted_click=True,
                        trigger=trigger_kind,
                        url=_path(page_url),
                    )
                finally:
                    await browser.close()
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "[BID][MODAL-FAILED] source=%s id=%s error_type=%s clicked=%s",
                source_name,
                project_id,
                type(exc).__name__,
                clicked,
            )
            transient = (
                isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "Timeout" in type(exc).__name__
            )
            return _result(
                False,
                "اجرای پنجرهٔ فرم پیشنهاد با خطای مرورگر متوقف شد"
                + ("؛ پیشنهادی ثبت نشد." if not clicked else "؛ نتیجهٔ کلیک قطعی نیست.")
                + f" ({type(exc).__name__})",
                transient=transient,
                submitted_click=clicked,
                url=_path(page_url),
            )


async def _fill_iframe(page: Any, value: str) -> None:
    body = page.frame_locator("[data-bidpilot-field='description-iframe']").first.locator("body")
    await body.click(timeout=bs._STEP_TIMEOUT_MS)
    await page.keyboard.press("Control+A")
    await page.keyboard.press("Delete")
    await bs._type_lines(page, value)


async def _page_title(page: Any, cleaner: Any = None) -> str:
    try:
        title = str(await page.title())
    except Exception:  # noqa: BLE001
        return ""
    return (cleaner(title) or title) if callable(cleaner) else title


def _auth_state(check: Any, html: str, auth_cfg: dict[str, Any]) -> dict[str, Any]:
    """Ask the site whether this page is signed in (unknown when it cannot tell)."""
    if not callable(check):
        return {"state": "unknown", "evidence": ""}
    try:
        state = check(html, auth_cfg or {})
    except TypeError:
        try:
            state = check(html)
        except Exception:  # noqa: BLE001 - the site hook must never break a bid
            return {"state": "unknown", "evidence": ""}
    except Exception:  # noqa: BLE001
        return {"state": "unknown", "evidence": ""}
    return state if isinstance(state, dict) else {"state": "unknown", "evidence": ""}


def _log_auth(source_name: str, project_id: str, state: dict[str, Any], where: str) -> None:
    log.info(
        "[BID][AUTH] source=%s id=%s state=%s evidence=%r where=%s",
        source_name,
        project_id,
        state.get("state") or "unknown",
        state.get("evidence") or "",
        where,
    )


def _logged_out_result(
    source_name: str,
    project_id: str,
    state: dict[str, Any],
    *,
    trigger: str = "",
    url: str = "",
) -> SubmissionResult:
    log.warning(
        "[BID][AUTH-FAILED] source=%s id=%s reason=not_logged_in trigger=%r evidence=%r",
        source_name,
        project_id,
        trigger,
        state.get("evidence") or "",
    )
    return _result(
        False,
        "صفحه پروژه در حالت مهمان (بدون نشست) باز شد؛ فرم پیشنهاد فقط برای کاربر "
        "واردشده باز می‌شود. یک‌بار در «/market» نشست این سایت را تازه کن و با /test بررسی کن.",
        reason_code="not_logged_in",
        auth_state="logged_out",
        auth_evidence=state.get("evidence") or "",
        trigger=trigger,
        url=url,
    )


def _path(url: str) -> str:
    from urllib.parse import urlsplit

    return urlsplit(url or "").path


async def _confirmed(page: Any, before: set[str], success_texts: list[str]) -> str:
    """Only a notice that appeared *after* this click can confirm the bid."""
    deadline = time.monotonic() + _CONFIRM_WAIT_S
    while time.monotonic() < deadline:
        try:
            notices = [str(n).strip() for n in await bs._visible_notices(page) if str(n).strip()]
            new = [n for n in notices if n not in before]
            if any(t in n for n in new for t in success_texts):
                return "new_notice"
            body = str(await page.evaluate("() => (document.body ? document.body.innerText : '')"))
            if success_texts and any(t in body for t in success_texts):
                return "page_text"
        except Exception:  # noqa: BLE001 - page navigating
            pass
        await asyncio.sleep(0.4)
    return ""


async def _safe_body(page: Any) -> str:
    try:
        return str(await page.evaluate("() => (document.body ? document.body.innerText : '')")).casefold()
    except Exception:  # noqa: BLE001
        return ""


__all__ = ["submit_proposal_modal"]
