"""Let the user's own LLM discover a site's proposal path — once — and validate it live.

The learner explores in ONE browser session on a real project page:
snapshot (only interactive elements, no hidden inputs, no values) -> LLM answers with the
next click or the final form description -> the click is performed / the fields are filled
with sample text. It NEVER presses the final submit button; the first real bid is the
final proof, and until then the stored path is simply "unverified".
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from ..jsonparse import parse_json_object
from ..logging_utils import scrub_sensitive
from ..sources import browser_submit as bs
from . import executor
from .schema import Playbook, PlaybookError, Step, check_selector, parse_playbook

log = logging.getLogger(__name__)

MAX_ROUNDS = 5
_SNAPSHOT_CHARS = 6000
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
  const out = [];
  const q = 'a,button,input,textarea,select,iframe,form,[contenteditable],[role=button],[data-href],[data-url]';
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
    out.push(item);
    if (out.length >= 70) break;
  }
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


async def _snapshot(page: Any) -> str:
    try:
        items = await page.evaluate(_SNAPSHOT_JS)
    except Exception:  # noqa: BLE001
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
                        page, out, site, base_url, llm_client, origin, max_rounds, hint, auth_cfg or {}
                    )
                finally:
                    await browser.close()
        except Exception as exc:  # noqa: BLE001
            log.warning("[PLAYBOOK][LEARN] site=%s error_type=%s", site, type(exc).__name__)
            out.reason, out.transient = f"browser_error:{type(exc).__name__}", True
            return out


async def _explore(page, out, site, base_url, llm, origin, max_rounds, hint, auth_cfg) -> LearnOutcome:
    steps: list[Step] = []
    feedback = ""
    for round_no in range(1, max_rounds + 1):
        out.rounds = round_no
        snippet, daily = await bs._site_limit(page)
        if snippet:
            out.limit = (snippet, daily)
            out.reason = "site_limit"
            return out
        prompt = f"{_INSTRUCTIONS}\n{('Site note: ' + hint) if hint else ''}\n{feedback}\nPage snapshot:\n{await _snapshot(page)}"
        started = time.monotonic()
        try:
            resp = await llm.complete(_SYSTEM, prompt, max_tokens=700)
        except Exception as exc:  # noqa: BLE001
            out.reason, out.transient = f"llm_error:{type(exc).__name__}", True
            return out
        answer = parse_json_object(getattr(resp, "text", "") or "")
        out.log.append(
            f"round {round_no}: {(answer or {}).get('action')} ({int((time.monotonic() - started) * 1000)}ms)"
        )
        if not answer:
            feedback = "Previous answer was not valid JSON. Answer with one JSON object only."
            continue
        action = str(answer.get("action", "")).lower()
        if action == "blocked":
            out.blocked, out.reason = True, str(answer.get("reason", "blocked"))[:160]
            return out
        try:
            if action == "click":
                selector = check_selector(str(answer.get("selector", "")))
                target = page.locator(selector).first
                if not await page.locator(selector).count():
                    raise ValueError("selector matches nothing on the page")
                await target.wait_for(state="visible", timeout=5_000)
                await target.click(timeout=bs._STEP_TIMEOUT_MS)
                await bs._settle_page(page)
                steps.append(Step(op="click", selector=selector, note=str(answer.get("why", ""))[:100]))
                feedback = ""
                continue
            if action == "form":
                candidate = _build(site, steps, answer, origin)
                problem = await _verify(page, candidate)
                if problem:
                    raise ValueError(problem)
                out.playbook = candidate
                out.reason = "learned"
                return out
            raise ValueError(f"unknown action {action!r}")
        except (PlaybookError, ValueError) as exc:
            feedback = f"Your previous answer was rejected: {str(exc)[:200]}. Fix it using only the snapshot."
        except Exception as exc:  # noqa: BLE001 - click timeout etc.
            feedback = f"The action failed in the browser ({type(exc).__name__}). Choose another element."
    out.reason = "not_found_in_rounds"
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
