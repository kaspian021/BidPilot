"""Client-side prices: the rendered fallback must see an amount the plain HTML lacks."""

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

pytest.importorskip("playwright.async_api")

from bidpilot.sources.rendered_fetch import html_has_amount, render_public_html  # noqa: E402

PAGE = b"""<html><body><main><ul><li id=p></li></ul></main>
<script>setTimeout(()=>{document.getElementById('p').textContent='60'+',000'+',000 \xd8\xaa\xd9\x88\xd9\x85\xd8\xa7\xd9\x86'},300)</script>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *args):
        pass


def test_rendered_html_contains_amount_missing_from_plain_html():
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/project/1"
        assert not html_has_amount(PAGE.decode("utf-8"))
        rendered = asyncio.run(render_public_html(url, timeout_s=15))
        assert rendered and "60,000,000" in rendered and html_has_amount(rendered)
    finally:
        server.shutdown()
