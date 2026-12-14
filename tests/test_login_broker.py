"""Step 4: the browser login broker, its per-user storage and the removed asks.

No browser and no network. A fake login page feeds the broker the same two
things a real one does: the page HTML and the browser storage state. The real
site profiles (``session.py`` evidence) decide whether the user is signed in.
"""

from __future__ import annotations

import asyncio
import http.server
import json
import stat
import sys
import threading
import time as real_time
import urllib.request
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
from bidpilot.login_broker import (
    WAIT_SIGNED_IN,
    WAIT_TIMEOUT,
    WAIT_WINDOW_CLOSED,
    LoginBroker,
)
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


# ------------------------------------------------------- a real local site
# A tiny HTTP server that serves one real HTML page: signed-out at first,
# signed-in after ``flip_after`` seconds. The waiter polls it over real HTTP
# with real time — no browser needed to prove detect + save + close + return.
class _LocalFlipSite:
    def __init__(self, out_html: str, in_html: str, *, flip_after: float | None):
        self._out = out_html.encode("utf-8")
        self._in = in_html.encode("utf-8")
        self.flip_after = flip_after
        self.started = real_time.monotonic()
        site = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API
                body = site.body()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:  # keep the test quiet
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.base_url = f"http://{host}:{port}"
        self.url = f"{self.base_url}/login"

    def signed_in(self) -> bool:
        if self.flip_after is None:
            return False
        return real_time.monotonic() - self.started >= self.flip_after

    def body(self) -> bytes:
        return self._in if self.signed_in() else self._out

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class _LiveHtmlPage:
    """A minimal page over the local site: reads the live HTML each poll and
    exposes a browser-like storage state that only holds the session cookie
    once the site itself shows the signed-in page."""

    def __init__(self, site: _LocalFlipSite) -> None:
        self.site = site
        self.closed = False
        self.polls = 0
        self.visited = ""

    async def goto(self, url: str) -> None:
        self.visited = url

    async def content(self) -> str:
        self.polls += 1
        with urllib.request.urlopen(self.site.url, timeout=5) as response:  # noqa: S310 - local test server
            return response.read().decode("utf-8")

    async def storage_state(self) -> dict:
        value = "session-live-111" if self.site.signed_in() else "guest"
        return {
            "cookies": [
                {"name": "PHPSESSID", "value": value, "domain": "127.0.0.1", "path": "/"},
            ],
            "origins": [],
        }

    async def wait(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    async def close(self) -> None:
        self.closed = True


def _site_broker(site: _LocalFlipSite, tmp_path: Path, *, timeout: float) -> LoginBroker:
    return LoginBroker(
        profile=profile_for(SETTINGS),
        base_url=site.base_url,
        login_url="/login",
        settings=SETTINGS,
        timeout_seconds=timeout,
        poll_seconds=0.2,
        user_id="111",
        session_root=tmp_path,
    )


def test_a_local_html_site_that_signs_in_after_a_second_is_detected_saved_and_closed(tmp_path):
    """The whole waiter against a real local page: it must notice the marker,
    save the state, close the window and return the session."""
    site = _LocalFlipSite(SIGNED_OUT, SIGNED_IN, flip_after=1.0)
    page = _LiveHtmlPage(site)
    broker = _site_broker(site, tmp_path, timeout=30.0)
    try:
        result = asyncio.run(broker.open_and_wait(page=page))
    finally:
        site.close()

    assert result is not None, "the signed-in page was never detected"
    assert broker.reason == WAIT_SIGNED_IN
    # It really waited for the site to flip — nothing was saved before that.
    assert result.waited_seconds >= 0.9
    assert page.polls >= 2
    assert "session-live-111" in result.cookie_header
    assert page.closed is True, "the window must close after the save"
    saved = json.loads(Path(result.storage_path).read_text(encoding="utf-8"))
    assert any(c["value"] == "session-live-111" for c in saved["cookies"])


def test_a_local_html_site_that_never_signs_in_times_out_closes_and_saves_nothing(tmp_path):
    site = _LocalFlipSite(SIGNED_OUT, SIGNED_IN, flip_after=None)  # never flips
    page = _LiveHtmlPage(site)
    broker = _site_broker(site, tmp_path, timeout=1.0)
    try:
        result = asyncio.run(broker.open_and_wait(page=page))
    finally:
        site.close()

    assert result is None
    assert broker.reason == WAIT_TIMEOUT
    assert page.closed is True, "timeout must still close the window"
    assert not list(tmp_path.rglob("*.json")), "a timeout must save nothing"


def test_the_user_closing_the_window_ends_the_wait_and_saves_nothing(tmp_path):
    class _WindowClosedPage(_LiveHtmlPage):
        def __init__(self, site: _LocalFlipSite) -> None:
            super().__init__(site)
            self.gone = False

        def is_closed(self) -> bool:
            return self.gone

        async def wait(self, seconds: float) -> None:
            await asyncio.sleep(seconds)
            self.gone = True  # the user closes the window during the wait

    site = _LocalFlipSite(SIGNED_OUT, SIGNED_IN, flip_after=None)
    page = _WindowClosedPage(site)
    broker = _site_broker(site, tmp_path, timeout=30.0)
    try:
        result = asyncio.run(broker.open_and_wait(page=page))
    finally:
        site.close()

    assert result is None
    assert broker.reason == WAIT_WINDOW_CLOSED
    assert page.closed is True
    assert not list(tmp_path.rglob("*.json")), "a closed window must save nothing"
