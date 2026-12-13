"""Let the user's own LLM discover a site's proposal path — once — and validate it live.

The learner explores in ONE browser session on a real project page:
snapshot (only interactive elements, no hidden inputs, no values) -> LLM answers with the
next click or the final form description -> the click is performed / the fields are filled
with sample text. It NEVER presses the final submit button; the first real bid is the
final proof, and until then the stored path is simply "unverified".
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from ..jsonparse import parse_json_object, salvage_truncated_object
from ..logging_utils import scrub_sensitive
from ..sources import browser_submit as bs
from . import executor
from .schema import Playbook, PlaybookError, Step, check_selector, parse_playbook

log = logging.getLogger(__name__)

#: each round costs an LLM call and ~40 s of browser time; a page that has not
#: given up its form in three rounds is not going to (real run: 6 rounds = 272 s)
MAX_ROUNDS = 3
_SNAPSHOT_CHARS = 8000
_LLM_TOKENS = 1200
#: A control that posts a NEW project is never the proposal trigger. In the real
#: run the learner clicked ``button[name=create-project]`` and left the project
#: page for /new-project, which blocked the whole playbook learning.
_NEVER_TRIGGER_RE = re.compile(
    r"create-project|new-project|post-project|post-project-btn|"
    r"ثبت[-\s]?پروژه|ایجاد[-\s]?پروژه|پروژه[-\s]?جدید",
    re.I,
)
#: /project/123/app -> /project/123 (the page family a learning click must stay in)
_PROJECT_PATH_RE = re.compile(r"^(/projects?/[^/?#]+)", re.I)
_SAMPLE = {
    "amount": "1000000",
    "days": "7",
    "valid_days": "3",
    "description": "این یک متن آزمایشی برای شناخت فرم است.",
}

_SNAPSHOT_JS = """
() => {
  const vis = (el) => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const KEY = /پیشنهاد|ارسال|ثبت|مبلغ|قیمت|بودجه|مدت|زمان تحویل|توضیح|bid|propos|offer|submit|send|apply|amount|price|budget|deliver|duration|descr|message|cover/i;
  const all = [];
  const q = 'a,button,input,textarea,select,iframe,form,[contenteditable],[role=button],[data-href],[data-url]';
  let order = 0;
  for (const el of document.querySelectorAll(q)) {
    const tag = el.tagName.toLowerCase(), type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'input' && (type === 'hidden' || type === 'password')) continue;
    if (tag !== 'form' && tag !== 'iframe' && !vis(el)) continue;
    const item = {t: tag};
    for (const a of ['id', 'name', 'type', 'placeholder', 'role', 'data-href', 'data-url', 'for', 'action']) {
      const v = el.getAttribute(a); if (v) item[a] = v.slice(0, 60);
    }
    const cls = (el.getAttribute('class') || '').split(/\\s+/).filter(Boolean).slice(0, 3).join('.');
    if (cls) item.c = cls.slice(0, 50);
    const txt = (el.innerText || el.value && tag === 'button' && el.value || '').replace(/\\s+/g, ' ').trim();
    if (txt && tag !== 'form' && tag !== 'textarea') item.x = txt.slice(0, 40);
    if (tag === 'form') item.hidden = !vis(el);
    const inChrome = !!el.closest('header,nav,footer,[role=navigation],[role=banner],[role=contentinfo]');
    const inForm = !!el.closest('form');
    const hay = [item.x, item.placeholder, item.name, item.id, item.c, item.action, item['data-href']].join(' ');
    let score = 0;
    if (tag === 'form' || tag === 'textarea' || tag === 'iframe') score += 6;
    if (inForm && (tag === 'input' || tag === 'select' || tag === 'button')) score += 5;
    if (KEY.test(hay)) score += 5;
    if (tag === 'button' || el.getAttribute('role') === 'button') score += 2;
    if (inChrome) score -= 6;
    if (tag === 'a' && !KEY.test(hay)) score -= 2;
    all.push({item, score, order: order++});
  }
  // keep the most relevant 70, but hand them over in page order so the LLM still reads a coherent page
  const keep = all.slice().sort((a, b) => b.score - a.score || a.order - b.order).slice(0, 70);
  keep.sort((a, b) => a.order - b.order);
  const out = keep.map((k) => k.item);
  if (all.length > out.length) out.push({t: 'meta', omitted: all.length - out.length});
  return out;
}
"""

_SYSTEM = (
    "You analyse a freelance marketplace page and tell a robot how to submit a proposal (bid). "
    "You only answer with one JSON object. Never invent selectors: use only elements present in the snapshot."
)

_INSTRUCTIONS = """Goal: find the path to submit a proposal for THIS project page.
Answer with exactly one JSON object, one of:
1) The proposal form is not visible yet and one click is needed:
   {"action":"click","selector":"<css selector of the button/link>","why":"<short>"}
2) The proposal form is visible:
   {"action":"form",
    "fields":{"amount":{"selector":"..","kind":"input"},
              "days":{"selector":"..","kind":"input"},            (omit if there is no such field)
              "valid_days":{"selector":"..","kind":"input"},      (omit if there is none)
              "description":{"selector":"..","kind":"textarea|tinymce|contenteditable|iframe"}},
    "submit_selector":"<the final send button inside the proposal form>",
    "success":{"text_contains":["<Persian text the site shows after success, if you can tell>"],
               "form_hidden":"<selector of the form that disappears after success>"}}
3) The page says the quota/limit is exhausted, the user is not logged in, or no bidding is possible:
   {"action":"blocked","reason":"<short>"}
Rules: selectors must be plain CSS (#id, [name=..], .class, tag). kind is one of input, textarea, tinymce,
contenteditable, iframe, select. Prefer ids and name attributes. Do not include any values, only selectors.
"""


@dataclass
class LearnOutcome:
    playbook: Playbook | None = None
    reason: str = ""
    #: ("snippet", is_daily) when the site itself said the quota is gone — not a failure.
    limit: tuple[str, bool] | None = None
    blocked: bool = False
    transient: bool = False
    rounds: int = 0
    log: list[str] = field(default_factory=list)
    #: selectors proven bad this round (left the project page, matched many elements)
    bad_selectors: list[str] = field(default_factory=list)


async def _snapshot(page: Any) -> str:
    try:
        items = await page.evaluate(_SNAPSHOT_JS)
    except Exception as exc:  # noqa: BLE001
        log.warning("[PLAYBOOK][LEARN] snapshot failed error_type=%s", type(exc).__name__)
        items = []
    import json

    text = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    ctx = await bs._page_context(page)
    head = f"path={ctx.get('path', '')} title={ctx.get('title', '')} notices={ctx.get('notices', [])}\n"
    return scrub_sensitive(head + text)[:_SNAPSHOT_CHARS]


def _build(site: str, steps: list[Step], answer: dict[str, Any], origin: str) -> Playbook:
    fields = dict(answer.get("fields") or {})
    steps = list(steps)
    first = next(iter(fields.values()), {}) if fields else {}
    form_wait = first.get("selector") if isinstance(first, dict) else None
    if form_wait and not any(s.op == "wait_visible" for s in steps):
        steps.append(Step(op="wait_visible", selector=check_selector(str(form_wait))))
    success = dict(answer.get("success") or {})
    success = {k: v for k, v in success.items() if v}
    if isinstance(success.get("text_contains"), str):
        success["text_contains"] = [success["text_contains"]]
    return parse_playbook(
        {
            "site": site,
            "steps": [s.model_dump(exclude_defaults=True) for s in steps],
            "fields": fields,
            "submit_selector": answer.get("submit_selector"),
            "success": success or {"text_contains": ["با موفقیت"]},
            "origin": origin,
            "notes": "learned automatically",
        }
    )


async def learn_site_path(
    *,
    site: str,
    page_url: str,
    base_url: str,
    cookies: Any,
    llm_client: Any,
    user_agent: str = "",
    bid_cfg: dict[str, Any] | None = None,
    auth_cfg: dict[str, Any] | None = None,
    origin: str = "learned",
    max_rounds: int = MAX_ROUNDS,
    hint: str = "",
    known_bad_selectors: list[str] | None = None,
) -> LearnOutcome:
    bid_cfg = bid_cfg or {}
    out = LearnOutcome()
    if llm_client is None:
        out.reason = "no_llm"
        return out
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        out.reason, out.transient = "no_playwright", True
        return out

    async with bs.browser_slot():
        try:
            async with async_playwright() as pw:
                browser = await bs.launch_browser(pw)
                if browser is None:
                    out.reason, out.transient = "no_browser", True
                    return out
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
                    nav = await page.goto(page_url, wait_until="commit", timeout=30_000)
                    await bs._settle_page(page)
                    if nav is not None and nav.status >= 400:
                        out.reason, out.transient = f"http_{nav.status}", True
                        return out
                    return await _explore(
                        page,
                        out,
                        site,
                        base_url,
                        llm_client,
                        origin,
                        max_rounds,
                        hint,
                        auth_cfg or {},
                        page_url=page_url,
                        known_bad_selectors=known_bad_selectors or [],
                    )
                finally:
                    await browser.close()
        except Exception as exc:  # noqa: BLE001
            log.warning("[PLAYBOOK][LEARN] site=%s error_type=%s", site, type(exc).__name__)
            out.reason, out.transient = f"browser_error:{type(exc).__name__}", True
            return out


def _note(out: LearnOutcome, site: str, round_no: int, level: int, message: str, **fields: Any) -> None:
    """One line per learning step: visible in the log AND kept on the outcome for diagnosis."""
    detail = " ".join(f"{k}={str(v)[:300]!r}" for k, v in fields.items())
    out.log.append(f"round {round_no}: {message} {detail}".strip())
    log.log(level, "[PLAYBOOK][LEARN] site=%s round=%s %s %s", site, round_no, message, detail)


def _project_family(path: str) -> str:
    """``/project/765964/app?x=1`` -> ``/project/765964`` ("" when not a project page)."""
    match = _PROJECT_PATH_RE.match(urlsplit(path or "").path if "://" in (path or "") else (path or ""))
    return match.group(1).casefold() if match else ""


def _still_on_project(current_url: str, page_url: str) -> bool:
    """True while the browser is still inside the project page it started on."""
    expected = _project_family(page_url)
    if not expected:
        return True
    current = urlsplit(current_url or "").path.casefold()
    return current == expected or current.startswith(expected + "/")


def _forbidden_control(text: str) -> str:
    """The matched control text when it posts a new project, else ""."""
    match = _NEVER_TRIGGER_RE.search(text or "")
    return match.group(0) if match else ""


async def _control_text(target: Any) -> str:
    try:
        return str(
            await target.evaluate(
                "(el) => [el.tagName, el.getAttribute('name'), el.getAttribute('id'), "
                "el.getAttribute('value'), (el.innerText || '')].join(' ')"
            )
        )
    except Exception:  # noqa: BLE001 - a detached node is handled by the caller
        return ""


async def _explore(
    page,
    out,
    site,
    base_url,
    llm,
    origin,
    max_rounds,
    hint,
    auth_cfg,
    *,
    page_url: str = "",
    known_bad_selectors: list[str] | None = None,
) -> LearnOutcome:
    steps: list[Step] = []
    feedback = ""
    start_url = page_url or str(page.url)
    banned: list[str] = [sel for sel in (known_bad_selectors or []) if sel]
    for round_no in range(1, max_rounds + 1):
        out.rounds = round_no
        snippet, daily = await bs._site_limit(page)
        if snippet:
            out.limit = (snippet, daily)
            out.reason = "site_limit"
            _note(out, site, round_no, logging.INFO, "site says the bid quota is used up", snippet=snippet)
            return out
        snap = await _snapshot(page)
        has_form = '"t":"form"' in snap
        has_control = any(f'"t":"{tag}"' in snap for tag in ("input", "textarea", "select"))
        _note(
            out,
            site,
            round_no,
            logging.INFO,
            "snapshot taken",
            path=urlsplit(page.url).path,
            chars=len(snap),
            has_form=has_form,
            has_control=has_control,
        )
        if round_no == 1 and not has_form and not has_control:
            # The form is drawn by JavaScript: the snapshot the model sees never
            # contains it, so every selector it invents matches nothing. Stop
            # here instead of burning the rounds and the user's key.
            out.reason = "static_page_without_form"
            _note(
                out,
                site,
                round_no,
                logging.INFO,
                "learning skipped: no form and no input in the static page",
            )
            return out
        banned_line = (
            "Never answer with these selectors, they already failed here: " + ", ".join(banned[:8]) + "\n"
            if banned
            else ""
        )
        prompt = (
            f"{_INSTRUCTIONS}\n{('Site note: ' + hint) if hint else ''}\n{banned_line}{feedback}"
            f"\nPage snapshot:\n{snap}"
        )
        started = time.monotonic()
        try:
            resp = await llm.complete(_SYSTEM, prompt, max_tokens=_LLM_TOKENS)
        except Exception as exc:  # noqa: BLE001
            out.reason, out.transient = f"llm_error:{type(exc).__name__}", True
            _note(
                out, site, round_no, logging.WARNING, "LLM call failed", error=f"{type(exc).__name__}: {exc}"
            )
            return out
        raw = getattr(resp, "text", "") or ""
        answer = parse_json_object(raw)
        salvaged = False
        if not answer:
            # An answer cut off by the token limit still names a finished click/blocked decision.
            partial = salvage_truncated_object(raw)
            if partial and str(partial.get("action", "")).lower() in {"click", "blocked"}:
                answer, salvaged = partial, True
        ms = int((time.monotonic() - started) * 1000)
        _note(
            out,
            site,
            round_no,
            logging.WARNING if (salvaged or not answer) else logging.INFO,
            "LLM answered",
            ms=ms,
            action=(answer or {}).get("action"),
            salvaged=salvaged,
            truncated=bool(getattr(resp, "truncated", False)),
            raw=scrub_sensitive(raw)[:400],
        )
        if not answer:
            feedback = (
                "Previous answer was not valid JSON (maybe cut off). Answer with ONE short JSON object only."
            )
            continue
        action = str(answer.get("action", "")).lower()
        if action == "blocked":
            # "blocked" is only a verdict about THIS project page. If a previous
            # click moved us elsewhere (e.g. /new-project), being "blocked" there
            # says nothing about the project and must not end the whole learning.
            if not _still_on_project(str(page.url), start_url):
                _note(
                    out,
                    site,
                    round_no,
                    logging.WARNING,
                    "blocked answer ignored: browser is not on the project page",
                    now_at=urlsplit(page.url).path,
                )
                await page.goto(start_url, wait_until="commit", timeout=30_000)
                await bs._settle_page(page)
                feedback = (
                    "The browser was on another page, so the answer was ignored. "
                    "You are back on the project page: find the control that opens the proposal form."
                )
                continue
            out.blocked, out.reason = True, str(answer.get("reason", "blocked"))[:160]
            _note(out, site, round_no, logging.WARNING, "page says bidding is blocked", reason=out.reason)
            return out
        try:
            if action == "click":
                selector = check_selector(str(answer.get("selector", "")))
                banned_hit = _forbidden_control(selector)
                if banned_hit:
                    if selector not in out.bad_selectors:
                        out.bad_selectors.append(selector)
                    raise ValueError(
                        f"{banned_hit!r} posts a NEW project; it is never the proposal trigger"
                    )
                locator = page.locator(selector)
                count = await locator.count()
                if not count:
                    raise ValueError("selector matches nothing on the page")
                if count > 1:
                    raise ValueError(
                        f"selector matches {count} elements; use one that matches exactly one"
                    )
                target = locator.first
                label = await _control_text(target)
                banned_hit = _forbidden_control(label)
                if banned_hit:
                    out.bad_selectors.append(selector)
                    banned.append(selector)
                    raise ValueError(
                        f"{banned_hit!r} posts a NEW project; it is never the proposal trigger"
                    )
                await target.wait_for(state="visible", timeout=5_000)
                await target.click(timeout=bs._STEP_TIMEOUT_MS)
                await bs._settle_page(page)
                landed = urlsplit(page.url).path
                # A click that leaves the project page (e.g. /new-project) proves
                # nothing about the proposal path and must never be replayed.
                if not _still_on_project(str(page.url), start_url):
                    if selector not in out.bad_selectors:
                        out.bad_selectors.append(selector)
                    if selector not in banned:
                        banned.append(selector)
                    _note(
                        out,
                        site,
                        round_no,
                        logging.WARNING,
                        "click left the project page",
                        selector=selector,
                        landed=landed,
                    )
                    await page.goto(start_url, wait_until="commit", timeout=30_000)
                    await bs._settle_page(page)
                    feedback = (
                        f"Your previous selector took the browser away from this project page "
                        f"to {landed or 'another page'} and was undone. Answer with a control that "
                        "opens the proposal form on THIS page."
                    )
                    continue
                steps.append(Step(op="click", selector=selector, note=str(answer.get("why", ""))[:100]))
                _note(
                    out,
                    site,
                    round_no,
                    logging.INFO,
                    "clicked",
                    selector=selector,
                    now_at=landed,
                )
                feedback = ""
                continue
            if action == "form":
                candidate = _build(site, steps, answer, origin)
                problem = await _verify(page, candidate)
                if problem:
                    raise ValueError(problem)
                out.playbook = candidate
                out.reason = "learned"
                _note(
                    out,
                    site,
                    round_no,
                    logging.INFO,
                    "form verified",
                    fields=sorted(candidate.fields),
                    submit=candidate.submit_selector,
                    steps=len(steps),
                )
                return out
            raise ValueError(f"unknown action {action!r}")
        except (PlaybookError, ValueError) as exc:
            feedback = f"Your previous answer was rejected: {str(exc)[:200]}. Fix it using only the snapshot."
            _note(out, site, round_no, logging.WARNING, "answer rejected", action=action, why=str(exc))
        except Exception as exc:  # noqa: BLE001 - click timeout etc.
            feedback = f"The action failed in the browser ({type(exc).__name__}). Choose another element."
            _note(
                out,
                site,
                round_no,
                logging.WARNING,
                "browser action failed",
                action=action,
                error=type(exc).__name__,
            )
    out.reason = "not_found_in_rounds"
    _note(out, site, max_rounds, logging.INFO, "stopped at the round cap", cap=max_rounds)
    return out


async def _verify(page: Any, playbook: Playbook) -> str:
    """Fill sample text into the proposed form and check the submit button — never click it."""
    for name in executor._FILL_ORDER:
        spec = playbook.fields.get(name)
        if spec is None:
            continue
        try:
            await page.locator(spec.selector).first.wait_for(state="attached", timeout=4_000)
            await executor._fill(page, name, spec, _SAMPLE[name])
        except Exception as exc:  # noqa: BLE001
            return f"field {name} could not be filled ({type(exc).__name__})"
    try:
        submit = page.locator(playbook.submit_selector).first
        await submit.wait_for(state="visible", timeout=4_000)
        if not await submit.is_enabled():
            return "submit button is disabled"
    except Exception as exc:  # noqa: BLE001
        return f"submit button not usable ({type(exc).__name__})"
    return ""
