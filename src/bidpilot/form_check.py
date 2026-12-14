"""Read one site's proposal form in a real browser — and never submit it.

The command ``bidpilot check-form --site <site> --project <url>`` answers four
questions for one project page:

* which URL the browser ended on;
* whether the proposal dialog opened after the site's own trigger click;
* which field names/placeholders the dialog holds;
* which label the final submit button carries.

It is safe by construction: the page script clicks one control whose label is a
trigger label from the site profile, and it never clicks the submit button. The
shared submit code (``submit_bid``) is not imported or called here.
"""

from __future__ import annotations

import logging
from typing import Any

from .sources.site_api import SiteProfile

log = logging.getLogger(__name__)

#: one page script: click the site's own trigger, then read the form controls.
_SNAPSHOT_JS = r"""
async ([spec]) => {
  const norm = (v) => String(v || '')
    .replace(/\u200c/g, ' ').replace(/ي/g, 'ی').replace(/ك/g, 'ک')
    .replace(/\s+/g, ' ').trim().toLowerCase();
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const text = (el) => norm(el.innerText || el.value || el.getAttribute('aria-label') || '');
  const wanted = (spec.trigger_labels || []).map(norm).filter(Boolean);
  const deny = (spec.trigger_deny_labels || []).map(norm).filter(Boolean);
  const submitLabels = (spec.submit_labels || []).map(norm).filter(Boolean);
  const isTrigger = (el) => {
    const value = text(el);
    if (!value) return false;
    if (deny.some((item) => value.includes(item))) return false;
    return wanted.some((item) => value.includes(item));
  };
  const controls = 'button, a, [role="button"], input[type="button"], input[type="submit"]';
  const triggers = Array.from(document.querySelectorAll(controls)).filter(vis).filter(isTrigger);
  let clicked = false;
  if (triggers.length) {
    try { triggers[0].click(); clicked = true; } catch (err) { clicked = false; }
  }
  await new Promise((resolve) => setTimeout(resolve, 2500));
  const dialogs = (spec.dialog_selectors || []);
  const roots = dialogs.length
    ? Array.from(document.querySelectorAll(dialogs.join(','))).filter(vis)
    : [];
  const scope = roots.length ? roots[0] : document.body;
  const fields = Array.from(scope.querySelectorAll('input, textarea, select'))
    .filter((el) => vis(el) && String(el.type || '').toLowerCase() !== 'hidden')
    .map((el) => ({
      tag: el.tagName.toLowerCase(),
      name: String(el.getAttribute('name') || ''),
      placeholder: String(el.getAttribute('placeholder') || ''),
      type: String(el.getAttribute('type') || ''),
    }))
    .slice(0, 25);
  const buttons = Array.from(scope.querySelectorAll('button, [role="button"], input[type="submit"]'))
    .filter(vis)
    .map(text)
    .filter(Boolean);
  const submit = buttons.find((label) => submitLabels.some((item) => label.includes(item))) || '';
  const dialog = scope !== document.body ? (scope.getAttribute('role') || scope.tagName.toLowerCase()) : '';
  return {
    url: location.href,
    trigger_found: triggers.length > 0,
    trigger_clicked: clicked,
    dialog_opened: roots.length > 0,
    dialog: dialog,
    fields: fields,
    buttons: buttons.slice(0, 15),
    submit_label: submit,
  };
}
"""


async def collect_snapshot(
    url: str,
    profile: SiteProfile,
    *,
    headless: bool = True,
    timeout_ms: int = 45_000,
) -> dict[str, Any]:
    """Open *url* in Chromium and read the proposal form. Submits nothing."""
    spec = profile.form.as_dict()
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {
            "url": url,
            "error": (
                'افزونه مرورگر نصب نیست؛ نصب: python -m pip install -e ".[browser]" '
                "و سپس python -m playwright install chromium"
            ),
            "trigger_found": False,
            "trigger_clicked": False,
            "dialog_opened": False,
            "fields": [],
            "submit_label": "",
        }
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=headless)
        try:
            page = await browser.new_page(locale="fa-IR", viewport={"width": 1280, "height": 900})
            page.set_default_timeout(timeout_ms)
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            try:
                await page.wait_for_load_state("networkidle", timeout=8_000)
            except Exception:  # noqa: BLE001 - a chatty page never goes idle; fine
                pass
            snapshot = await page.evaluate(_SNAPSHOT_JS, [spec])
        finally:
            await browser.close()
    log.info(
        "[CHECK-FORM] site=%s dialog=%s trigger=%s fields=%s submit=%r",
        profile.name,
        snapshot.get("dialog_opened"),
        snapshot.get("trigger_found"),
        len(snapshot.get("fields") or []),
        snapshot.get("submit_label"),
    )
    return dict(snapshot)


def report_lines(snapshot: dict[str, Any]) -> list[str]:
    """The exact, short output of the check command."""
    lines = [f"page: {snapshot.get('url') or ''}"]
    if snapshot.get("error"):
        lines.append(f"error: {snapshot['error']}")
        return lines
    if snapshot.get("dialog_opened"):
        lines.append(f"dialog: opened ({snapshot.get('dialog') or 'container'})")
    elif snapshot.get("trigger_found"):
        lines.append("dialog: not opened (trigger clicked, no dialog found)")
    else:
        lines.append("dialog: not opened (no trigger on the page)")
    fields = snapshot.get("fields") or []
    if not fields:
        lines.append("field: none")
    for field in fields:
        name = str(field.get("name") or "").strip()
        placeholder = str(field.get("placeholder") or "").strip()
        label = name or placeholder or f"<{field.get('tag') or 'field'}>"
        extra = f" [{field.get('type')}]" if field.get("type") else ""
        lines.append(f"field: {label}{extra}")
    lines.append(f"submit: {snapshot.get('submit_label') or 'not found'}")
    return lines


__all__ = ["collect_snapshot", "report_lines"]
