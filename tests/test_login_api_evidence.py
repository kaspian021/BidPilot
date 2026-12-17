"""Ponisha-style login: the page shows nothing, only the API call proves it.

After a real sign-in the Ponisha home page has neither «خروج» nor the guest
header pair, and the session cookie is an opaque blob. The only reliable proof
is the Bearer token the site's own JavaScript sends to its API and the API
accepts. The broker must save the session from that, and a guest page or a
refused token must never count.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time

from bidpilot.config import Secrets  # noqa: F401  (keeps import order stable with other login tests)
from bidpilot.login_broker import (
    WAIT_SIGNED_IN,
    WAIT_TIMEOUT,
    WAIT_WINDOW_CLOSED,
    LoginBroker,
    PlaywrightLoginPage,
)
from bidpilot.sources.ponisha.adapter import load_default_settings
from bidpilot.sources.ponisha.profile import PROFILE

SETTINGS = load_default_settings()
HOME_NO_MARKERS = "<html><body><header><a href='/'>پونیشا</a></header><main>پروژه‌ها</main></body></html>"
GUEST_HEADER = "<html><header><a>ورود</a><a>ثبت‌نام</a></header></html>"
SIGNED_IN_HEADER = "<html><header><a href='/users/logout'>خروج</a></header></html>"


def _jwt(sub: str = "4277243", exp: int | None = None) -> str:
    def part(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part({'sub': sub, 'exp': exp or int(time.time()) + 3600})}.sig"


class Page:
    def __init__(
        self,
        token_after: int | None,
        token: str | None = None,
        close_after: int | None = None,
        html: str = HOME_NO_MARKERS,
        cookie_change_after: int | None = None,
    ) -> None:
        self.polls = 0
        self.token_after = token_after
        self.token = token or _jwt()
        self.close_after = close_after
        self.html = html
        self.cookie_change_after = cookie_change_after
        self.closed = False
        self.watched: list[str] = []

    def watch_api(self, hosts):
        self.watched = list(hosts)

    def captured_token(self):
        if self.token_after is not None and self.polls > self.token_after:
            return self.token
        return None

    def is_closed(self):
        return self.close_after is not None and self.polls > self.close_after

    async def content(self):
        self.polls += 1
        return self.html

    async def storage_state(self):
        cookie = "opaque"
        if self.cookie_change_after is not None and self.polls > self.cookie_change_after:
            cookie = "changed"
        return {
            "cookies": [{"name": "pss-at", "value": cookie, "domain": ".ponisha.ir", "path": "/"}],
            "origins": [],
        }

    async def wait(self, seconds):
        await asyncio.sleep(0)

    async def close(self):
        self.closed = True


def _broker(tmp_path, timeout=5.0):
    return LoginBroker(
        profile=PROFILE,
        base_url="https://ponisha.ir",
        login_url="/users/login",
        settings=SETTINGS,
        timeout_seconds=timeout,
        poll_seconds=0.0,
        user_id="7806301378",
        session_root=tmp_path,
    )


def test_api_bearer_token_is_saved_only_with_signed_in_web_evidence(tmp_path):
    page = Page(token_after=-1, html=SIGNED_IN_HEADER)
    broker = _broker(tmp_path)
    result = asyncio.run(broker.open_and_wait(page=page))
    assert result is not None and broker.reason == WAIT_SIGNED_IN
    assert result.token and result.token == page.token  # saved for the API calls
    assert page.closed
    assert "ponisha.ir" in page.watched and "api.ponisha.ir" in page.watched


def test_api_token_does_not_override_guest_header_evidence(tmp_path):
    page = Page(token_after=0, html=GUEST_HEADER)
    broker = _broker(tmp_path, timeout=0.2)

    assert asyncio.run(broker.open_and_wait(page=page)) is None
    assert broker.reason == WAIT_TIMEOUT
    assert not list(tmp_path.rglob("*.json"))


def test_api_token_and_cookie_change_do_not_prove_web_login(tmp_path):
    page = Page(token_after=0, cookie_change_after=1)
    broker = _broker(tmp_path, timeout=0.2)

    assert asyncio.run(broker.open_and_wait(page=page)) is None
    assert broker.reason == WAIT_TIMEOUT
    assert not list(tmp_path.rglob("*.json"))


def test_without_an_api_token_the_unmarked_page_is_not_a_login(tmp_path):
    page = Page(token_after=None)
    broker = _broker(tmp_path, timeout=0.2)
    assert asyncio.run(broker.open_and_wait(page=page)) is None
    assert broker.reason == WAIT_TIMEOUT
    assert not list(tmp_path.rglob("*.json"))


def test_an_expired_api_token_does_not_count(tmp_path):
    page = Page(token_after=0, token=_jwt(exp=int(time.time()) - 60))
    broker = _broker(tmp_path, timeout=0.2)
    assert asyncio.run(broker.open_and_wait(page=page)) is None


def test_closing_the_window_first_still_saves_nothing(tmp_path):
    page = Page(token_after=None, close_after=2)
    broker = _broker(tmp_path)
    assert asyncio.run(broker.open_and_wait(page=page)) is None
    assert broker.reason == WAIT_WINDOW_CLOSED


class _Req:
    def __init__(self, url, auth=None):
        self.url, self.headers = url, ({"authorization": auth} if auth else {})


class _Resp:
    def __init__(self, url, status, auth=None):
        self.status, self.request = status, _Req(url, auth)


def test_the_real_page_only_keeps_tokens_the_api_accepted():
    page = PlaywrightLoginPage(chromium=None, base_url="https://ponisha.ir", headed=False)
    page._api_hosts = {"api.ponisha.ir"}
    page._on_response(_Resp("https://api.ponisha.ir/api/v1/users/me", 401, "Bearer dead"))  # refused
    page._on_response(_Resp("https://api.ponisha.ir/api/v1/users/me", 200))  # guest: no header
    page._on_response(_Resp("https://tracker.example/x", 200, "Bearer other"))  # foreign host
    assert page.captured_token() is None
    page._on_response(_Resp("https://api.ponisha.ir/api/v1/users/me", 200, "Bearer good.token.value"))
    assert page.captured_token() == "good.token.value"
