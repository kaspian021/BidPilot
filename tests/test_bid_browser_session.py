"""The bid browser must open as the signed-in user, with the full saved state."""

from __future__ import annotations

import httpx

from bidpilot import sessions
from bidpilot.config import AppConfig, Profile, Secrets
from bidpilot.credentials import SiteCredentials
from bidpilot.sources.browser_submit import new_site_context
from bidpilot.sources.ponisha.adapter import PonishaSource

STATE = {
    "cookies": [{"name": "pss-at", "value": "blob", "domain": ".ponisha.ir", "path": "/", "httpOnly": True}],
    "origins": [{"origin": "https://ponisha.ir", "localStorage": [{"name": "k", "value": "v"}]}],
}


class FakeBrowser:
    def __init__(self):
        self.options = None
        self.context = FakeContext()

    async def new_context(self, **options):
        self.options = options
        return self.context


class FakeContext:
    def __init__(self):
        self.added = None
        self.routes = []

    async def add_cookies(self, specs):
        self.added = specs

    async def route(self, pattern, handler):
        self.routes.append((pattern, handler))


class FakeRequest:
    def __init__(self, url, headers=None):
        self.url = url
        self.headers = headers or {}


class FakeRoute:
    def __init__(self, url, headers=None):
        self.request = FakeRequest(url, headers)
        self.continued = False
        self.continued_headers = None

    async def continue_(self, headers=None):
        self.continued = True
        self.continued_headers = headers


async def test_saved_state_is_loaded_whole_instead_of_the_cookie_header():
    browser = FakeBrowser()
    await new_site_context(browser, {"locale": "fa-IR"}, httpx.Cookies(), "https://ponisha.ir", STATE)
    assert browser.options["storage_state"] == STATE and browser.context.added is None


async def test_without_a_saved_state_the_cookie_jar_is_copied():
    browser = FakeBrowser()
    jar = httpx.Cookies()
    jar.set("sid", "1", domain="ponisha.ir", path="/")
    await new_site_context(browser, {"locale": "fa-IR"}, jar, "https://ponisha.ir", None)
    assert "storage_state" not in browser.options
    assert browser.context.added and browser.context.added[0]["name"] == "sid"


async def test_http_client_preserves_duplicate_cookie_scopes_from_saved_browser_state(monkeypatch, tmp_path):
    state = {
        "cookies": [
            {
                "name": "PHPSESSID",
                "value": "dashboard-session",
                "domain": ".ponisha.ir",
                "path": "/dashboard",
                "httpOnly": True,
            },
            {
                "name": "PHPSESSID",
                "value": "site-session",
                "domain": ".ponisha.ir",
                "path": "/",
                "httpOnly": True,
            },
            {
                "name": "unrelated",
                "value": "must-not-leak",
                "domain": "other.example",
                "path": "/",
            },
        ],
        "origins": [],
    }
    monkeypatch.setenv("BIDPILOT_SESSION_DIR", str(tmp_path))
    sessions.write_storage_state("ponisha", "42", state)
    source = _source(
        monkeypatch,
        tmp_path,
        sessions.cookie_header(state, "https://ponisha.ir"),
    )
    observed = {}

    async def handler(request):
        observed[request.url.path] = request.headers.get("cookie", "")
        return httpx.Response(200)

    async with httpx.AsyncClient(
        base_url="https://ponisha.ir",
        cookies=source.cookies(),
        transport=httpx.MockTransport(handler),
    ) as client:
        await client.get("/")
        await client.get("/dashboard/profile")

    assert observed["/"] == "PHPSESSID=site-session"
    assert "PHPSESSID=dashboard-session" in observed["/dashboard/profile"]
    assert "PHPSESSID=site-session" in observed["/dashboard/profile"]
    assert "must-not-leak" not in observed["/dashboard/profile"]


async def test_bearer_token_is_added_only_to_the_configured_https_api_origin():
    browser = FakeBrowser()
    auth = {
        "api_base_url": "https://api.ponisha.ir/api/v1",
        "token": "secret-token",
        "header": "Authorization",
        "prefix": "Bearer",
    }
    await new_site_context(browser, {"locale": "fa-IR"}, httpx.Cookies(), "https://ponisha.ir", STATE, auth)

    assert len(browser.context.routes) == 1
    pattern, handler = browser.context.routes[0]
    assert pattern == "https://api.ponisha.ir/**"

    api_route = FakeRoute("https://api.ponisha.ir/api/v1/users/me", {"accept": "application/json"})
    await handler(api_route)
    assert api_route.continued
    assert api_route.continued_headers["Authorization"] == "Bearer secret-token"

    website_route = FakeRoute("https://ponisha.ir/project/123", {"accept": "text/html"})
    await handler(website_route)
    assert website_route.continued
    assert "Authorization" not in (website_route.continued_headers or {})


def _source(monkeypatch, tmp_path, cookie: str) -> PonishaSource:
    monkeypatch.setenv("BIDPILOT_SESSION_DIR", str(tmp_path))
    source = PonishaSource(
        settings={},
        config=AppConfig(profile=Profile(first_name="a", full_name="a b")),
        secrets=Secrets(_env_file=None),
    )
    source._credential_chat_id = "42"
    source.credentials = SiteCredentials(site="ponisha", method="token", cookie=cookie)
    return source


def test_state_is_used_only_while_it_matches_the_stored_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("BIDPILOT_SESSION_DIR", str(tmp_path))
    sessions.write_storage_state("ponisha", "42", STATE)
    header = sessions.cookie_header(STATE, "https://ponisha.ir")
    assert header
    assert _source(monkeypatch, tmp_path, header).browser_storage_state() == STATE
    assert _source(monkeypatch, tmp_path, "pss-at=someone-else").browser_storage_state() is None
