"""Replay a validated :class:`Playbook` in a real browser.

Contract with the rest of the bot:

* never click the final button when ``dry_run`` is set (used while learning);
* click it at most once per call (a retry could create a duplicate bid);
* site limits / captcha / login problems are *not* path problems and are reported
  as such, so they can never trigger a re-learn;
* every failure says whether the *path* looks broken (``path_problem``).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from urllib.parse import urljoin

from ..models import SubmissionResult, SubmissionStatus
from ..sources import browser_submit as bs
from .schema import FieldSpec, Playbook

log = logging.getLogger(__name__)

_FILL_ORDER = ("amount", "days", "valid_days", "description")
_CONFIRM_WAIT_S = 10.0
_VISIBLE_WAIT_MS = 6_000
# Fallback evidence, read ONLY from visible toasts/alerts (never from page body text):
# a learned path cannot know the site's success wording before the first real bid.
_GENERIC_OK = ("با موفقیت ثبت", "با موفقیت ارسال", "پیشنهاد شما ثبت", "پیشنهاد شما ارسال", "successfully")
_GENERIC_BAD = ("ناموفق", "خطا", "نشد", "نمی‌توان", "نمیتوان", "الزامی", "نامعتبر", "failed", "error")
_CHALLENGE_WORDS = ("captcha", "cloudflare", "access denied", "تأیید کنید ربات نیستید")


def _result(
    ok: bool | None,
    message: str,
    *,
    path_problem: bool = False,
    dry: bool = False,
    extra: dict[str, Any] | None = None,
    **flags: Any,
) -> SubmissionResult:
    status = (
        SubmissionStatus.DRY_RUN
        if dry and ok
        else SubmissionStatus.SUBMITTED
        if ok
        else SubmissionStatus.FAILED
    )
    debug = {"engine": "playbook", "path_problem": path_problem, **(extra or {})}
    return SubmissionResult(status=status, message=message, payload_debug=debug, **flags)


def _values(amount: Any, days: Any, description: str, valid_days: Any) -> dict[str, str]:
    out = {"amount": str(amount), "description": description}
    if days not in (None, ""):
        out["days"] = str(days)
    if valid_days not in (None, ""):
        out["valid_days"] = str(valid_days)
    return out


async def _fill(page: Any, name: str, spec: FieldSpec, value: str) -> None:
    control = page.locator(spec.selector).first
    if spec.kind == "iframe":
        body = page.frame_locator(spec.selector).first.locator("body")
        await body.click(timeout=bs._STEP_TIMEOUT_MS)
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Delete")
        await bs._type_lines(page, value)
        if not bs._contains_probe(await body.inner_text(timeout=bs._STEP_TIMEOUT_MS), value):
            raise RuntimeError("iframe editor did not take the text")
        return
    if spec.kind == "select":
        try:
            await control.select_option(value=value, timeout=bs._STEP_TIMEOUT_MS)
        except Exception:  # noqa: BLE001
            await control.select_option(label=value, timeout=bs._STEP_TIMEOUT_MS)
        return
    if name == "description" and spec.kind in ("textarea", "tinymce", "contenteditable"):
        await bs._human_fill_message(page, page, control, value)
    else:
        await bs._human_fill_input(page, control, name, value)
    if spec.mirror_selector:
        mirror = page.locator(spec.mirror_selector).first
        held = str(await mirror.evaluate("(el) => el.value || ''"))
        if not bs._contains_probe(held, value):
            await mirror.evaluate(bs._SET_VALUE_JS, value)


async def _run_steps(page: Any, playbook: Playbook, debug: dict[str, Any]) -> SubmissionResult | None:
    for index, step in enumerate(playbook.steps):
        try:
            if step.op == "wait_ms":
                await asyncio.sleep((step.ms or 0) / 1000)
            elif step.op == "check_limit":
                pass
            else:
                target = page.locator(step.selector or "").first
                if step.op == "wait_visible":
                    await target.wait_for(state="visible", timeout=_VISIBLE_WAIT_MS)
                elif step.op == "scroll_into_view":
                    await target.scroll_into_view_if_needed(timeout=bs._STEP_TIMEOUT_MS)
                else:  # click
                    await target.wait_for(state="visible", timeout=_VISIBLE_WAIT_MS)
                    await target.click(timeout=bs._STEP_TIMEOUT_MS)
                    await bs._settle_page(page)
        except Exception as exc:  # noqa: BLE001
            snippet, daily = await bs._site_limit(page)
            if snippet:
                return bs._limit_result(snippet, daily, debug)
            if step.optional:
                continue
            return _result(
                False,
                f"مسیر ذخیره‌شدهٔ سایت در گام {index + 1} ({step.op}) پیش نرفت.",
                path_problem=True,
                extra={**debug, "failed_step": index + 1, "error_type": type(exc).__name__},
            )
        snippet, daily = await bs._site_limit(page)
        if snippet:
            return bs._limit_result(snippet, daily, debug)
    return None


async def _confirmation_baseline(page: Any, playbook: Playbook) -> dict[str, Any]:
    """Capture pre-submit state so stale page text cannot confirm a new bid."""
    try:
        body = await page.evaluate("() => (document.body ? document.body.innerText : '')")
    except Exception:
        body = ""
    try:
        notices = [str(value).strip() for value in await bs._visible_notices(page) if str(value).strip()]
    except Exception:
        notices = []
    form_visible = None
    if playbook.success.form_hidden:
        try:
            locator = page.locator(playbook.success.form_hidden).first
            if await locator.count():
                form_visible = bool(await locator.is_visible())
        except Exception:
            form_visible = None
    return {"body": str(body or ""), "notices": notices, "form_visible": form_visible}


async def _confirmed(
    page: Any, playbook: Playbook, before_url: str, baseline: dict[str, Any] | None = None
) -> str | None:
    """Confirm only evidence that appeared as a result of this one submit click."""
    success = playbook.success
    baseline = baseline or {}
    try:
        if (
            success.url_contains
            and page.url != before_url
            and any(t in page.url for t in success.url_contains)
        ):
            return "url"
        if success.text_contains:
            text = str(await page.evaluate("() => (document.body ? document.body.innerText : '')"))
            old_text = str(baseline.get("body") or "")
            if any(t in text and t not in old_text for t in success.text_contains):
                return "new_text"
        if success.form_hidden and baseline.get("form_visible") is True:
            if not await page.locator(success.form_hidden).first.is_visible():
                return "form_hidden_transition"
        notices = [str(value).strip() for value in await bs._visible_notices(page) if str(value).strip()]
        old_notices = set(baseline.get("notices") or [])
        new_notices = [value for value in notices if value not in old_notices]
        if any(
            any(g in notice for g in _GENERIC_OK)
            and not any(b in notice for b in _GENERIC_BAD)
            for notice in new_notices
        ):
            return "new_notice"
    except Exception:  # noqa: BLE001 - page navigating: try again on the next poll
        return None
    return None

async def run_playbook(
    playbook: Playbook,
    *,
    page_url: str,
    base_url: str,
    cookies: Any,
    amount: Any,
    days: Any,
    description: str,
    valid_days: Any = None,
    dry_run: bool = False,
    user_agent: str = "",
    bid_cfg: dict[str, Any] | None = None,
    auth_cfg: dict[str, Any] | None = None,
    source_name: str = "",
    project_id: str = "",
    version: int | None = None,
) -> SubmissionResult:
    bid_cfg = bid_cfg or {}
    auth_cfg = auth_cfg or {}
    debug: dict[str, Any] = {"playbook_site": playbook.site, "playbook_version": version}
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return bs._failure("افزونهٔ مرورگر نصب نیست؛ پیشنهاد ثبت نشد.", pause_source=True, debug=debug)

    values = _values(amount, days, description, valid_days)
    started = time.monotonic()
    page = None
    async with bs.browser_slot():
        try:
            async with async_playwright() as playwright:
                browser = await bs.launch_browser(playwright)
                if browser is None:
                    return bs._failure(
                        "مرورگر در دسترس نیست؛ پیشنهاد ثبت نشد.", pause_source=True, debug=debug
                    )
                try:
                    options: dict[str, Any] = {"locale": "fa-IR"}
                    if user_agent.strip():
                        options["user_agent"] = user_agent.strip()
                    context = await browser.new_context(**options)
                    specs = bs._browser_cookies(cookies, base_url)
                    if specs:
                        await context.add_cookies(specs)
                    await bs._block_page_noise(context)
                    page = await context.new_page()
                    page.set_default_timeout(12_000)
                    target = urljoin(base_url, playbook.start_path) if playbook.start_path else page_url
                    nav = await page.goto(
                        target,
                        wait_until="commit",
                        timeout=int(float(bid_cfg.get("page_load_timeout_seconds") or 30) * 1000),
                    )
                    await bs._settle_page(page)
                    if nav is not None and nav.status >= 400:
                        return _result(
                            False,
                            f"صفحهٔ سایت باز نشد (HTTP {nav.status}).",
                            extra={**debug, "transient": True},
                            http_status=nav.status,
                        )
                    if bs._origin(str(page.url)) != bs._origin(base_url):
                        return _result(False, "صفحه به دامنهٔ دیگری هدایت شد؛ متوقف شد.", extra=debug)
                    body = (await page.locator("body").inner_text(timeout=12_000)).casefold()
                    logged = [str(m).casefold() for m in (auth_cfg.get("logged_in_markers") or []) if m]
                    login = [str(m).casefold() for m in (auth_cfg.get("login_markers") or []) if m]
                    if logged and not any(m in body for m in logged) and any(m in body for m in login):
                        return _result(False, "ورود در نشست مرورگر تأیید نشد؛ کوکی را تازه کن.", extra=debug)
                    if any(word in body for word in _CHALLENGE_WORDS):
                        return _result(
                            False,
                            "سایت کپچا یا صفحهٔ محدودیت نشان داد؛ دور زده نمی‌شود.",
                            extra=debug,
                            javascript_required=True,
                        )
                    snippet, daily = await bs._site_limit(page)
                    if snippet:
                        return bs._limit_result(snippet, daily, debug)

                    failed = await _run_steps(page, playbook, debug)
                    if failed is not None:
                        return failed

                    for name in _FILL_ORDER:
                        spec = playbook.fields.get(name)
                        if spec is None or name not in values:
                            continue
                        try:
                            await page.locator(spec.selector).first.wait_for(
                                state="attached", timeout=_VISIBLE_WAIT_MS
                            )
                            await _fill(page, name, spec, values[name])
                        except Exception as exc:  # noqa: BLE001
                            snippet, daily = await bs._site_limit(page)
                            if snippet:
                                return bs._limit_result(snippet, daily, debug)
                            return _result(
                                False,
                                f"فیلد «{name}» طبق مسیر ذخیره‌شده پیدا یا پر نشد.",
                                path_problem=True,
                                extra={**debug, "failed_field": name, "error_type": type(exc).__name__},
                            )

                    submit = page.locator(playbook.submit_selector).first
                    try:
                        await submit.wait_for(state="visible", timeout=_VISIBLE_WAIT_MS)
                        if not await submit.is_enabled():
                            raise RuntimeError("submit disabled")
                    except Exception as exc:  # noqa: BLE001
                        return _result(
                            False,
                            "دکمهٔ ارسال طبق مسیر ذخیره‌شده پیدا نشد.",
                            path_problem=True,
                            extra={**debug, "error_type": type(exc).__name__},
                        )
                    if dry_run:
                        return _result(True, "آزمایش مسیر موفق بود (بدون ارسال).", dry=True, extra=debug)

                    baseline = await _confirmation_baseline(page, playbook)
                    before_url = str(page.url)
                    await submit.click(timeout=bs._STEP_TIMEOUT_MS)  # exactly one click, never retried
                    deadline = time.monotonic() + _CONFIRM_WAIT_S
                    while time.monotonic() < deadline:
                        how = await _confirmed(page, playbook, before_url, baseline)
                        if how:
                            return _result(
                                True,
                                "پیشنهاد با مسیر ذخیره‌شدهٔ سایت ثبت شد.",
                                extra={
                                    **debug,
                                    "confirmed_by": how,
                                    "ms": int((time.monotonic() - started) * 1000),
                                },
                            )
                        snippet, daily = await bs._site_limit(page)
                        if snippet:
                            return bs._limit_result(snippet, daily, debug)
                        await asyncio.sleep(0.4)
                    notices = [n[:200] for n in (await bs._visible_notices(page))[:4]]
                    # The site answered with its own words -> content problem, not a broken path.
                    return _result(
                        False,
                        "ثبت پیشنهاد تأیید نشد"
                        + (f": «{notices[0]}»" if notices else "؛ نشانهٔ موفقیت دیده نشد."),
                        path_problem=not notices,
                        extra={**debug, "site_notices": notices, "submitted_click": True},
                    )
                finally:
                    await browser.close()
        except Exception as exc:  # noqa: BLE001
            log.warning("[PLAYBOOK] run failed site=%s error_type=%s", playbook.site, type(exc).__name__)
            transient = (
                isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "Timeout" in type(exc).__name__
            )
            return _result(
                False,
                f"اجرای مسیر با خطای مرورگر متوقف شد ({type(exc).__name__}).",
                extra={**debug, "transient": transient},
            )
