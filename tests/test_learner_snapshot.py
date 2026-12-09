"""The path learner must show the LLM the proposal controls even on a page full of navigation."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from bidpilot.sitepath import learner

pytest.importorskip("playwright")

NAV = "".join(f'<li><a href="/p/{i}">پروژه شماره {i}</a></li>' for i in range(150))
PAGE = f"""<!doctype html><html><body>
<header><nav><ul>{NAV}</ul></nav></header>
<main><h1>پروژه</h1>
<form id="bidform" action="/bid" method="post">
  <input name="amount" placeholder="مبلغ پیشنهادی">
  <textarea name="description" placeholder="توضیحات"></textarea>
  <button type="submit" id="send">ارسال پیشنهاد</button>
</form></main>
<footer><a href="/about">درباره ما</a></footer>
</body></html>""".encode()


class _H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *a):
        pass


def test_proposal_form_survives_a_page_with_150_navigation_links():
    srv = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}/"

    async def go():
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            page = await browser.new_page()
            await page.goto(url)
            items = await page.evaluate(learner._SNAPSHOT_JS)
            snap = await learner._snapshot(page)
            await browser.close()
            return items, snap

    try:
        items, snap = asyncio.run(go())
    finally:
        srv.shutdown()

    tags = [i["t"] for i in items]
    assert "form" in tags and "textarea" in tags
    assert any(i.get("id") == "send" for i in items), "the submit button was cut off"
    assert any(i.get("name") == "amount" for i in items)
    assert len([i for i in items if i["t"] != "meta"]) <= 70
    assert any(i["t"] == "meta" and i["omitted"] > 0 for i in items)
    assert '"id":"send"' in snap
    json.loads(snap.split("\n", 1)[1])  # still valid JSON for the LLM
