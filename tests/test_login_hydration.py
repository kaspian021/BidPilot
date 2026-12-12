"""A client-rendered login page must be interactive before we type and click."""

import asyncio

import pytest

pw = pytest.importorskip("playwright.async_api")

from bidpilot.sources import browser_submit as bs  # noqa: E402

NEXT_PAGE = """<html><body><div id="__next"><form action="/users/login" method="get">
<input name="phone"><button>go</button></form></div>
<script id="__NEXT_DATA__" type="application/json">{}</script>
<script>setTimeout(()=>{document.querySelector('form')['__reactProps$abc']={};}, %d)</script>
</body></html>"""

STATIC_PAGE = "<html><body><div id='app'><form><input name='u'></form></div></body></html>"


async def _run(html: str, timeout: float):
    async with pw.async_playwright() as p:
        browser = await p.chromium.launch()
        try:
            page = await browser.new_page()
            await page.set_content(html)
            return await bs._wait_hydrated(page, timeout)
        finally:
            await browser.close()


def test_waits_until_react_binds_to_the_form():
    state, elapsed = asyncio.run(_run(NEXT_PAGE % 1500, 10))
    assert state == "yes" and elapsed >= 1000


def test_never_hydrating_next_page_times_out_instead_of_submitting():
    state, _ = asyncio.run(_run(NEXT_PAGE % 60000, 1.5))
    assert state == "timeout"


def test_plain_page_is_not_delayed():
    state, elapsed = asyncio.run(_run(STATIC_PAGE, 10))
    assert state == "na" and elapsed < 1500
