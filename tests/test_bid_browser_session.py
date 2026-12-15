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

    async def add_cookies(self, specs):
        self.added = specs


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
