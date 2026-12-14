"""Step 4: the browser login broker, its per-user storage and the removed asks.

No browser and no network. A fake login page feeds the broker the same two
things a real one does: the page HTML and the browser storage state. The real
site profiles (``session.py`` evidence) decide whether the user is signed in.
"""

from __future__ import annotations

import asyncio
import json
import stat
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from bidpilot import sessions
from bidpilot.cli import app
from bidpilot.config import AppConfig, Secrets
from bidpilot.credentials import (
    SiteCredentials,
    save_site_credentials,
    save_verified_site_credentials,
    site_credentials,
)
from bidpilot.login_broker import LoginBroker, PlaywrightLoginPage
from bidpilot.login_service import LoginOutcome, login_and_save
from bidpilot.settings_store import SettingsStore
from bidpilot.sources.karlancer.profile import KarlancerProfile
from bidpilot.sources.parscoders.adapter import load_default_settings
from bidpilot.sources.parscoders.profile import profile_for

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
SIGNED_IN = (FIXTURES / "parscoders_project.html").read_text(encoding="utf-8")
SIGNED_OUT = (FIXTURES / "parscoders_logged_out.html").read_text(encoding="utf-8")
SETTINGS = load_default_settings()


def cookie_state(value: str, domain: str = ".parscoders.com") -> dict:
    return {
        "cookies": [
            {"name": "PHPSESSID", "value": value, "domain": domain, "path": "/"},
            {
                "name": "REMEMBERME",
                "value": f"{value}-remember",
                "domain": domain,
                "path": "/",
            },
        ],
        "origins": [],
    }


def token_state(token: str, origin: str = "https://karlancer.com") -> dict:
    return {
        "cookies": [],
        "origins": [{"origin": origin, "localStorage": [{"name": "auth-token", "value": token}]}],
    }


class FakeLoginPage:
    """One browser window: a list of (html, storage state) snapshots."""

    def __init__(self, snapshots, now):
        self.snapshots = list(snapshots)
        self.now = now
        self.index = 0
        self.closed = False
        self.visited = ""

    async def goto(self, url: str) -> None:
        self.visited = url

    async def content(self) -> str:
        return self.snapshots[min(self.index, len(self.snapshots) - 1)][0]

    async def storage_state(self) -> dict:
        return self.snapshots[min(self.index, len(self.snapshots) - 1)][1]

    async def wait(self, seconds: float) -> None:
        self.now[0] += seconds
        self.index += 1

    async def close(self) -> None:
        self.closed = True


class LocalHtmlLoginPage:
    """Fake a local HTML page whose site-owned auth marker changes after one second."""

    def __init__(self, path: Path, now):
        self.path = path
        self.now = now
        self.closed = False

    async def snapshot(self):
        return self.path.read_text(encoding="utf-8"), cookie_state("local-live-session")

    async def content(self):
        return (await self.snapshot())[0]

    async def storage_state(self):
        return (await self.snapshot())[1]

    async def wait(self, seconds: float):
        self.now[0] += seconds
        if self.now[0] >= 1.0:
            self.path.write_text(
                '<html><header><a href="/dashboard">داشبورد</a></header></html>',
                encoding="utf-8",
            )

    async def close(self):
        self.closed = True


class ClosedLoginPage(FakeLoginPage):
    def is_closed(self):
        return True


def run_broker(monkeypatch, tmp_path, *, user_id, snapshots, site="parscoders", profile=None, timeout=10):
    now = [0.0]
    page = FakeLoginPage(snapshots, now)
    broker = LoginBroker(
        profile=profile or profile_for(SETTINGS),
        base_url="https://parscoders.com",
        login_url="/login",
        settings=SETTINGS,
        timeout_seconds=timeout,
        poll_seconds=1.0,
        user_id=user_id,
        session_root=tmp_path,
    )
    result = asyncio.run(broker.open_and_wait(page=page, clock=lambda: now[0]))
    return broker, page, result


def test_the_site_session_evidence_ends_the_wait_and_saves_the_state(monkeypatch, tmp_path):
    broker, page, result = run_broker(
        monkeypatch,
        tmp_path,
        user_id="111",
        snapshots=[
            (SIGNED_OUT, cookie_state("guest")),
            (SIGNED_IN, cookie_state("session-111")),
        ],
    )

    assert result is not None
    assert result.site == "parscoders"
    assert "PHPSESSID=session-111" in result.cookie_header
    assert page.closed is True
    saved = json.loads(Path(result.storage_path).read_text(encoding="utf-8"))
    assert any(c["value"] == "session-111" for c in saved["cookies"])


def test_two_users_never_share_a_session(monkeypatch, tmp_path):
    _, _, first = run_broker(
        monkeypatch,
        tmp_path,
        user_id="111",
        snapshots=[(SIGNED_IN, cookie_state("cookie-for-111"))],
    )
    _, _, second = run_broker(
        monkeypatch,
        tmp_path,
        user_id="222",
        snapshots=[(SIGNED_IN, cookie_state("cookie-for-222"))],
    )

    first_path = Path(first.storage_path)
    second_path = Path(second.storage_path)
    assert first_path != second_path
    assert first_path.parent.name == second_path.parent.name == "parscoders"
    assert first_path.name == "111.json"
    assert second_path.name == "222.json"
    assert "cookie-for-222" not in first_path.read_text(encoding="utf-8")
    assert "cookie-for-111" not in second_path.read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes only")
def test_the_session_file_is_private_to_the_user(monkeypatch, tmp_path):
    _, _, result = run_broker(
        monkeypatch, tmp_path, user_id="333", snapshots=[(SIGNED_IN, cookie_state("s3"))]
    )
    mode = stat.S_IMODE(Path(result.storage_path).stat().st_mode)
    assert mode == 0o600


def test_timeout_closes_the_browser_and_keeps_nothing(monkeypatch, tmp_path):
    _, page, result = run_broker(
        monkeypatch,
        tmp_path,
        user_id="444",
        snapshots=[(SIGNED_OUT, cookie_state("never"))],
        timeout=3,
    )

    assert result is None
    assert page.closed is True
    assert not list(tmp_path.rglob("*.json"))


def test_a_local_html_login_marker_is_detected_after_it_changes(tmp_path):
    html_path = tmp_path / "local-login.html"
    html_path.write_text(
        '<html><nav><a href="/login">ورود</a></nav></html>',
        encoding="utf-8",
    )
    now = [0.0]
    page = LocalHtmlLoginPage(html_path, now)
    broker = LoginBroker(
        profile=profile_for(SETTINGS),
        base_url="https://parscoders.com",
        login_url="/login",
        settings=SETTINGS,
        timeout_seconds=3.0,
        poll_seconds=0.25,
        user_id="local-html-user",
        session_root=tmp_path / "sessions",
    )

    result = asyncio.run(broker.open_and_wait(page=page, clock=lambda: now[0]))

    assert result is not None
    assert result.waited_seconds >= 1.0
    assert page.closed is True
    saved = json.loads(Path(result.storage_path).read_text(encoding="utf-8"))
    assert any(item["value"] == "local-live-session" for item in saved["cookies"])


def test_a_closed_login_window_is_not_reported_as_timeout_or_saved(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    page = ClosedLoginPage([(SIGNED_OUT, cookie_state("never"))], [0.0])

    outcome = asyncio.run(
        login_and_save(
            "parscoders",
            "closed-user",
            config=AppConfig(),
            secrets=Secrets(),
            store=store,
            page=page,
            session_root=tmp_path / "sessions",
        )
    )

    assert outcome.ok is False
    assert "پنجرهٔ ورود بسته شد" in outcome.message
    assert site_credentials("parscoders", store, chat_id="closed-user").ready is False
    assert not list((tmp_path / "sessions").rglob("*.json"))
    assert page.closed is True


def test_playwright_page_reads_latest_popup_dom_and_live_localstorage_and_closes_all():
    class FakePage:
        def __init__(self, url, html, local_items):
            self.url = url
            self._html = html
            self._local_items = local_items

        def is_closed(self):
            return False

        async def content(self):
            return self._html

        async def evaluate(self, _script):
            return self._local_items

    class FakeContext:
        def __init__(self, pages):
            self.pages = pages
            self.closed = False

        async def storage_state(self):
            return {"cookies": [], "origins": []}

        async def close(self):
            self.closed = True

    class FakeBrowser:
        def __init__(self):
            self.connected = True
            self.closed = False

        def is_connected(self):
            return self.connected

        async def close(self):
            self.closed = True
            self.connected = False

    class FakePlaywright:
        def __init__(self):
            self.chromium = object()
            self.stopped = False

        async def stop(self):
            self.stopped = True

    old_page = FakePage("https://karlancer.com/login", "old tab", [])
    popup = FakePage(
        "https://karlancer.com/dashboard",
        "new popup",
        [{"name": "auth-token", "value": "live-token-from-popup"}],
    )
    runtime = FakePlaywright()
    browser = FakeBrowser()
    context = FakeContext([old_page, popup])
    page = PlaywrightLoginPage(runtime, headed=True)
    page._browser = browser
    page._context = context
    page._page = old_page

    html, state = asyncio.run(page.snapshot())
    assert html == "new popup"
    assert sessions.local_storage_value(state, "auth-token") == "live-token-from-popup"
    asyncio.run(page.close())
    assert context.closed and browser.closed and runtime.stopped


def test_a_karlancer_token_in_localstorage_counts_as_signed_in(monkeypatch, tmp_path):
    profile = KarlancerProfile()
    now = [0.0]
    page = FakeLoginPage([("<html><body>پنل</body></html>", token_state("aaa.bbb.ccc"))], now)
    broker = LoginBroker(
        profile=profile,
        base_url="https://karlancer.com",
        login_url="/login",
        settings={},
        timeout_seconds=5,
        poll_seconds=1.0,
        user_id="555",
        session_root=tmp_path,
    )

    result = asyncio.run(broker.open_and_wait(page=page, clock=lambda: now[0]))

    assert result is not None
    assert result.auth_mode == "bearer_local_storage"
    assert result.token == "aaa.bbb.ccc"
    saved = json.loads(Path(result.storage_path).read_text(encoding="utf-8"))
    values = [
        item["value"]
        for origin in saved["origins"]
        for item in origin["localStorage"]
        if item["name"] == "auth-token"
    ]
    assert values == ["aaa.bbb.ccc"]


def test_the_parscoders_cookie_session_reaches_the_existing_credentials_object(monkeypatch, tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    now = [0.0]
    page = FakeLoginPage([(SIGNED_IN, cookie_state("session-777"))], now)

    outcome = asyncio.run(
        login_and_save(
            "parscoders",
            "777",
            config=AppConfig(),
            secrets=Secrets(),
            store=store,
            page=page,
            session_root=tmp_path / "sessions",
        )
    )

    assert outcome.ok is True
    stored = site_credentials("parscoders", store, chat_id="777")
    assert stored.cookies["PHPSESSID"] == "session-777"
    assert stored.verified is True
    assert stored.ready is True
    other = site_credentials("parscoders", store, chat_id="888")
    assert other.ready is False
    assert store.get("users.777.credentials.parscoders.cookie")
    assert store.get("users.888.credentials.parscoders.cookie") is None


def test_a_timed_out_login_keeps_no_credentials(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    now = [0.0]
    page = FakeLoginPage([(SIGNED_OUT, cookie_state("never"))], now)

    outcome = asyncio.run(
        login_and_save(
            "parscoders",
            "999",
            config=AppConfig(),
            secrets=Secrets(),
            store=store,
            page=page,
            session_root=tmp_path / "sessions",
            timeout_seconds=2,
            poll_seconds=1.0,
        )
    )

    assert outcome.ok is False
    assert site_credentials("parscoders", store, chat_id="999").ready is False
    assert not list((tmp_path / "sessions").rglob("*.json"))


# ------------------------------------------------------- the removed asks/stores
def test_a_password_can_no_longer_be_written_or_read(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    save_site_credentials(store, "parscoders", method="cookie", password="secret-pw")
    save_verified_site_credentials(store, "parscoders", password="secret-pw")

    assert store.get("credentials.parscoders.password") is None
    assert store.get("users.1.credentials.parscoders.password") is None
    assert not hasattr(SiteCredentials("parscoders"), "password")


def test_the_bot_no_longer_offers_a_password_or_cookie_ask():
    source = (ROOT / "src" / "bidpilot" / "bot.py").read_text(encoding="utf-8")
    assert "login-method:" not in source
    assert "login-cookie:" not in source
    assert "discard_unverified_password" not in source
    assert 'callback_data": f"login:{site}"' in source


def test_the_cli_login_command_prints_the_path_and_never_a_secret(monkeypatch, tmp_path):
    async def fake_login(site, user_id=None, **kwargs):
        return LoginOutcome(
            site=site,
            user_id=str(user_id),
            ok=True,
            message="✅ ورود ثبت شد.",
            storage_path=str(tmp_path / "parscoders" / "local.json"),
        )

    monkeypatch.setattr("bidpilot.login_service.login_and_save", fake_login)
    result = CliRunner().invoke(app, ["login", "--site", "parscoders"])

    assert result.exit_code == 0, result.output
    assert "local.json" in result.output
    assert "هرگز دیده نشد" in result.output
    assert "PHPSESSID" not in result.output


def test_session_paths_are_built_from_the_user_id_and_never_global(tmp_path):
    one = sessions.session_path("ponisha", "100", root=tmp_path)
    two = sessions.session_path("ponisha", "200", root=tmp_path)
    assert one != two
    assert one.name == "100.json"
    with pytest.raises(ValueError):
        sessions.session_path("../escape", "100", root=tmp_path)
