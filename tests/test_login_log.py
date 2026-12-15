"""The browser-login diagnostics file: complete journey, zero secrets.

``data/logs/login.log`` (overridden per test with ``BIDPILOT_LOGIN_LOG``)
must record every step of a login attempt — start, polls with evidence,
save, timeout, close — and must never contain a cookie value or a token,
neither in the file nor in the structured events.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from bidpilot.config import AppConfig, Secrets
from bidpilot.login_broker import LoginBroker
from bidpilot.login_log import login_log_path, safe_url
from bidpilot.login_service import login_and_save
from bidpilot.settings_store import SettingsStore
from bidpilot.sources.parscoders.adapter import load_default_settings
from bidpilot.sources.parscoders.profile import profile_for

SETTINGS = load_default_settings()
ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
SIGNED_IN = (FIXTURES / "parscoders_project.html").read_text(encoding="utf-8")
SIGNED_OUT = (FIXTURES / "parscoders_logged_out.html").read_text(encoding="utf-8")

SECRET_COOKIE = "TOP-SECRET-COOKIE-VALUE-123"


def _cookie_state(value: str) -> dict:
    return {
        "cookies": [
            {"name": "PHPSESSID", "value": value, "domain": ".parscoders.com", "path": "/"},
        ],
        "origins": [],
    }


class FakeLoginPage:
    """Snapshots of (html, storage state); no browser, no network."""

    def __init__(self, snapshots: list[tuple[str, dict]]) -> None:
        self.snapshots = list(snapshots)
        self.index = 0
        self.closed = False

    async def goto(self, url: str) -> None:
        return None

    async def content(self) -> str:
        return self.snapshots[min(self.index, len(self.snapshots) - 1)][0]

    async def storage_state(self) -> dict:
        return self.snapshots[min(self.index, len(self.snapshots) - 1)][1]

    async def wait(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        self.index += 1

    async def close(self) -> None:
        self.closed = True


def _broker(tmp_path: Path, *, timeout: float) -> LoginBroker:
    return LoginBroker(
        profile=profile_for(SETTINGS),
        base_url="https://parscoders.com",
        login_url="/login",
        settings=SETTINGS,
        timeout_seconds=timeout,
        poll_seconds=0.05,
        user_id="111",
        session_root=tmp_path,
    )


def test_the_login_log_records_the_whole_journey_and_never_a_secret(tmp_path, monkeypatch, caplog):
    log_file = tmp_path / "login.log"
    monkeypatch.setenv("BIDPILOT_LOGIN_LOG", str(log_file))
    page = FakeLoginPage(
        [
            (SIGNED_OUT, _cookie_state("guest")),
            (SIGNED_IN, _cookie_state(SECRET_COOKIE)),
        ]
    )
    broker = _broker(tmp_path / "sessions", timeout=10.0)

    with caplog.at_level(logging.DEBUG, logger="bidpilot.event"):
        result = asyncio.run(broker.open_and_wait(page=page))

    assert result is not None
    text = log_file.read_text(encoding="utf-8")

    # The journey is complete, step by step.
    for step_name in ("start", "poll", "saved", "waiter_done"):
        assert f"step={step_name}" in text, f"missing step={step_name} in login log"
    assert "reason=signed_in" in text
    # Evidence decisions carry state and a marker — never raw HTML.
    assert "state=logged_out" in text
    assert "state=logged_in" in text
    assert "cookies=1" in text
    # Counts and booleans only: the cookie value itself appears nowhere.
    assert SECRET_COOKIE not in text
    assert SECRET_COOKIE not in caplog.text
    assert "PHPSESSID=" not in text
    # The structured event mirrors the save for events.jsonl / console.
    assert "LOGIN_BROKER_SAVED" in caplog.text
    # The saved session file itself still holds the real cookie (it must).
    saved = json.loads(Path(result.storage_path).read_text(encoding="utf-8"))
    assert any(c["value"] == SECRET_COOKIE for c in saved["cookies"])


def test_a_timeout_is_logged_and_saves_nothing(tmp_path, monkeypatch):
    log_file = tmp_path / "login.log"
    monkeypatch.setenv("BIDPILOT_LOGIN_LOG", str(log_file))
    page = FakeLoginPage([(SIGNED_OUT, _cookie_state("guest"))])
    broker = _broker(tmp_path / "sessions", timeout=0.3)

    result = asyncio.run(broker.open_and_wait(page=page))

    assert result is None
    text = log_file.read_text(encoding="utf-8")
    assert "step=timeout" in text
    assert "reason=timeout" in text
    assert "step=waiter_done" in text
    assert not list((tmp_path / "sessions").rglob("*.json"))
    assert page.closed is True


def test_login_service_records_config_save_and_outcome(tmp_path, monkeypatch):
    log_file = tmp_path / "login.log"
    monkeypatch.setenv("BIDPILOT_LOGIN_LOG", str(log_file))
    store = SettingsStore(tmp_path / "settings.json")
    page = FakeLoginPage([(SIGNED_IN, _cookie_state(SECRET_COOKIE))])

    outcome = asyncio.run(
        login_and_save(
            "parscoders",
            "777",
            config=AppConfig(),
            secrets=Secrets(),
            store=store,
            page=page,
            session_root=tmp_path / "sessions",
            timeout_seconds=5,
            poll_seconds=0.05,
        )
    )

    assert outcome.ok is True
    text = log_file.read_text(encoding="utf-8")
    for step_name in (
        "site_config",
        "broker_ready",
        "start",
        "poll",
        "saved",
        "credentials_saved",
        "outcome",
    ):
        assert f"step={step_name}" in text, f"missing step={step_name} in login log"
    assert "ok=true" in text
    assert "has_cookie=true" in text
    # Nothing secret: neither the cookie value nor its assignment.
    assert SECRET_COOKIE not in text
    assert "PHPSESSID=" not in text
    # The credentials store got the real value — only the log is blind to it.
    assert store.get("users.777.credentials.parscoders.cookie")


def test_safe_url_never_keeps_a_query_or_fragment():
    assert safe_url("https://x.test/login?code=SECRET#tok") == "https://x.test/login"
    assert safe_url("https://x.test/a?b=1") == "https://x.test/a"
    assert safe_url("") == ""
    assert safe_url(None) == ""


def test_the_login_log_path_follows_the_environment(tmp_path, monkeypatch):
    target = tmp_path / "nested" / "login.log"
    monkeypatch.setenv("BIDPILOT_LOGIN_LOG", str(target))
    assert login_log_path() == target
    monkeypatch.delenv("BIDPILOT_LOGIN_LOG")
    assert login_log_path().name == "login.log"


def test_tail_returns_the_last_lines_of_the_log(tmp_path, monkeypatch):
    from bidpilot.login_log import tail

    log_file = tmp_path / "login.log"
    monkeypatch.setenv("BIDPILOT_LOGIN_LOG", str(log_file))
    assert tail(3) == []  # nothing written yet
    log_file.write_text("line1\n\nline2\nline3\n", encoding="utf-8")
    assert tail(2) == ["line2", "line3"]


class _UrlFakePage(FakeLoginPage):
    """Fake page that also reports a live URL (for the url_hit diagnostic)."""

    def __init__(self, snapshots: list[tuple[str, dict]], url: str) -> None:
        super().__init__(snapshots)
        self._live_url = url

    def current_url(self) -> str:
        return self._live_url


def test_poll_lines_report_when_the_live_url_hits_the_check_path(tmp_path, monkeypatch):
    log_file = tmp_path / "login.log"
    monkeypatch.setenv("BIDPILOT_LOGIN_LOG", str(log_file))
    page = _UrlFakePage([(SIGNED_OUT, _cookie_state("guest"))], "https://parscoders.com/dashboard?tab=1")
    broker = _broker(tmp_path / "sessions", timeout=0.3)

    assert asyncio.run(broker.open_and_wait(page=page)) is None

    assert "url_hit=true" in log_file.read_text(encoding="utf-8")


def test_poll_lines_say_false_when_the_url_is_off_the_check_path(tmp_path, monkeypatch):
    log_file = tmp_path / "login.log"
    monkeypatch.setenv("BIDPILOT_LOGIN_LOG", str(log_file))
    page = _UrlFakePage([(SIGNED_OUT, _cookie_state("guest"))], "https://parscoders.com/login")
    broker = _broker(tmp_path / "sessions", timeout=0.3)

    assert asyncio.run(broker.open_and_wait(page=page)) is None

    assert "url_hit=false" in log_file.read_text(encoding="utf-8")


def test_waited_seconds_reports_the_real_wait_on_timeout(tmp_path, monkeypatch):
    log_file = tmp_path / "login.log"
    monkeypatch.setenv("BIDPILOT_LOGIN_LOG", str(log_file))
    page = FakeLoginPage([(SIGNED_OUT, _cookie_state("guest"))])
    broker = _broker(tmp_path / "sessions", timeout=0.3)

    assert asyncio.run(broker.open_and_wait(page=page)) is None

    assert broker.reason == "timeout"
    # The real elapsed wait — not the configured 300s default (the old bug
    # reported `waited_s=300` for a 59-second attempt).
    assert 0.25 <= broker.waited_seconds < 60


def test_evidence_changes_are_logged_even_when_the_state_stays(tmp_path, monkeypatch, caplog):
    log_file = tmp_path / "login.log"
    monkeypatch.setenv("BIDPILOT_LOGIN_LOG", str(log_file))
    # Two logged-out pages with *different* evidence (parscoders guest
    # markers): only the second evidence string changes, the state does not.
    # («پنل کاربری» is avoided — it is also a logged_in marker there.)
    page = FakeLoginPage(
        [
            ('<html><body><a href="/login">ورود</a></body></html>', _cookie_state("guest")),
            ('<html><body><a href="/login">ورود / ثبت‌نام</a></body></html>', _cookie_state("guest")),
        ]
    )
    broker = _broker(tmp_path / "sessions", timeout=0.3)

    with caplog.at_level(logging.DEBUG, logger="bidpilot.event"):
        assert asyncio.run(broker.open_and_wait(page=page)) is None

    assert caplog.text.count("LOGIN_BROKER_EVIDENCE") == 2
    assert "control:ورود" in caplog.text
    assert "control:ورود / ثبت‌نام" in caplog.text


def test_a_changed_session_cookie_signs_in_when_the_dom_has_no_marker(tmp_path, monkeypatch):
    # The live ponisha homepage after login: no «خروج», no guest pair —
    # state stays unknown — but the session cookie itself changed.
    log_file = tmp_path / "login.log"
    monkeypatch.setenv("BIDPILOT_LOGIN_LOG", str(log_file))
    plain = "<html><body><main>سلام</main></body></html>"
    page = FakeLoginPage(
        [
            (plain, _cookie_state("guest-session")),
            (plain, _cookie_state("logged-in-session")),
        ]
    )
    broker = _broker(tmp_path / "sessions", timeout=10.0)

    result = asyncio.run(broker.open_and_wait(page=page))

    assert result is not None
    text = log_file.read_text(encoding="utf-8")
    assert "session_cookie_changed:PHPSESSID" in text
    assert "state=logged_in" in text
    # The values themselves never reach the log — only the change flag.
    assert "guest-session" not in text
    assert "logged-in-session" not in text


def test_a_session_cookie_change_never_overrides_explicit_logged_out(tmp_path, monkeypatch):
    # While the login form or the guest header is on screen, a cookie
    # rotation must not be mistaken for a completed login.
    log_file = tmp_path / "login.log"
    monkeypatch.setenv("BIDPILOT_LOGIN_LOG", str(log_file))
    login_html = '<html><body><input type="password"></body></html>'
    guest_html = (
        '<html><body><header><a href="/users/login">ورود</a>'
        '<a href="/users/register">ثبت‌نام</a></header></body></html>'
    )
    page = FakeLoginPage(
        [
            (login_html, _cookie_state("before-session")),
            (guest_html, _cookie_state("rotated-session")),
        ]
    )
    broker = _broker(tmp_path / "sessions", timeout=0.3)

    assert asyncio.run(broker.open_and_wait(page=page)) is None

    text = log_file.read_text(encoding="utf-8")
    assert "reason=timeout" in text
    # The conflict is visible in the log for diagnosis…
    assert "session_cookie_changed=true" in text
    # …but the values are not.
    assert "before-session" not in text
    assert "rotated-session" not in text
