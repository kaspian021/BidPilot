"""Fetch a PUBLIC page after its JavaScript ran (for sites that draw prices client-side).

Used only as a fallback when the plain HTTP HTML lacks the data (e.g. Ponisha's project
budget). Anonymous: no cookies are sent, so no account data is involved. Concurrency is
capped because each render starts a headless browser.
"""

from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

_MONEY = re.compile(r"\d{1,3}(?:,\d{3})+(?:\s|<[^>]*>)*(?:تومان|ریال)")
_GATE = asyncio.Semaphore(2)
_BLOCKED = {"image", "media", "font"}


def html_has_amount(html: str) -> bool:
    """True when the HTML already contains a formatted amount such as 60,000,000."""
    return bool(_MONEY.search(html or ""))


async def render_public_html(
    url: str,
    *,
    wait_amount: bool = True,
    timeout_s: float = 25.0,
    wait_ms: int = 0,
    same_site_only: bool = True,
) -> str | None:
    """Return the rendered HTML of ``url`` or ``None`` (never raises)."""
    host = (urlsplit(url).hostname or "").casefold()
    if not host:
        return None
    async with _GATE:
        try:
            from playwright.async_api import async_playwright
        except Exception:  # noqa: BLE001 - playwright is optional
            log.info("[RENDER] playwright not installed; skipping rendered fetch")
            return None
        try:
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True)
                try:
                    context = await browser.new_context(locale="fa-IR")
                    page = await context.new_page()

                    async def guard(route):  # same-site only; skip heavy assets
                        request = route.request
                        req_host = (urlsplit(request.url).hostname or "").casefold()
                        same_site = req_host == host or req_host.endswith("." + host)
                        if request.resource_type in _BLOCKED or (same_site_only and not same_site):
                            await route.abort()
                        else:
                            await route.continue_()

                    await context.route("**/*", guard)
                    await page.goto(url, wait_until="domcontentloaded", timeout=int(timeout_s * 1000))
                    if wait_amount:
                        try:
                            await page.wait_for_function(
                                "() => /\\d{1,3}(,\\d{3})+\\s*(تومان|ریال)/.test(document.body ? document.body.innerText : '')",
                                timeout=int(min(timeout_s, 12.0) * 1000),
                            )
                        except Exception:  # noqa: BLE001 - page may have no amount at all
                            pass
                    if wait_ms > 0:
                        await page.wait_for_timeout(int(wait_ms))
                    return await page.content()
                finally:
                    await browser.close()
        except Exception as exc:  # noqa: BLE001
            log.info("[RENDER] failed host=%s error_type=%s", host, type(exc).__name__)
            return None


__all__ = ["html_has_amount", "render_public_html"]
