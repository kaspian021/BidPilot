"""The session check must judge the *project list*, not the account dashboard.

Ponisha's `/dashboard` is a client-rendered Next.js shell: its HTML has no
project cards at all. Reading the listing off that page marked a perfectly
logged-in account as unreadable (`session_ok_listing_unreadable`) and blocked
the run. The readability question now comes from the same list URL
`fetch_projects()` reads, and the log says which URL it was.
"""

from __future__ import annotations

import dataclasses
import logging
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from bidpilot import sitecheck
from bidpilot.config import AppConfig, Profile, RuntimeConfig, Secrets
from bidpilot.settings_store import SettingsStore
from bidpilot.sources.html_market import ListingCheck, with_page_param
from bidpilot.sources.ponisha.adapter import PonishaSource

ROOT = Path(__file__).resolve().parents[1]
USER_ID = 4277243
SEARCH_URL = f"https://ponisha.ir/search/projects?filterSkillsByUserId={USER_ID}"
DASHBOARD_URL = "https://ponisha.ir/dashboard"
PAGE1 = (ROOT / "tests/fixtures/ponisha_search_page1.html").read_text(encoding="utf-8")
SHELL = '<html><body><div id="__next"></div><script id="__NEXT_DATA__">{}</script></body></html>'
COOKIE_VALUE = "session-cookie-value-never-logged"


def _config() -> AppConfig:
    return AppConfig(
        profile=Profile(first_name="علی", full_name="علی"),
        runtime=RuntimeConfig(submit_mode="dry_run", request_timeout_seconds=5),
    )


def _source(**settings) -> PonishaSource:
    source = PonishaSource(
        settings={"discovery": {"mode": "selectors"}, **settings},
        config=_config(),
        secrets=Secrets(_env_file=None),
    )
    # Never depend on the machine's real saved session.
    source.credentials = dataclasses.replace(
        source.credentials,
        cookie=f"pss-at={COOKIE_VALUE}",
        method="cookie",
    )
    return source


class _FakeSource:
    """A source whose dashboard is a shell but whose list is readable."""

    def __init__(
        self,
        session_ok: bool,
        listing: ListingCheck,
        *,
        reason: str = "no_logged_in_marker_found",
        api_token: bool = False,
    ):
        self.name = "ponisha"
        self._session_ok = session_ok
        self._listing = listing
        self._reason = reason
        self._api_token = api_token
        self.site_profile = SimpleNamespace(require_web_session_for_api_token=True)
        self.last_verify_report: dict[str, object] = {}

    async def verify_session(self):
        self.last_verify_report = {
            "ok": self._session_ok,
            "reason_code": (
                "token_accepted_by_api"
                if self._session_ok and self._api_token
                else "session_ok"
                if self._session_ok
                else self._reason
            ),
            "visible_text_chars": 90,
            "next_js_shell": True,
        }
        return self._session_ok, "صفحه باز شد."

    async def check_listing(self):
        return self._listing

    async def healthcheck(self):  # pragma: no cover - check_listing wins
        raise AssertionError("the check must use check_listing when the source offers it")

    async def aclose(self):
        return None


class _ReadyCreds:
    method = "cookie"
    ready = True
    summary = "کوکی ثبت شده"


@pytest.fixture()
def wired(monkeypatch, tmp_path):
    store = SettingsStore(str(tmp_path / "settings.json"))
    store.update({"marketplace.name": "ponisha"})
    monkeypatch.setattr(
        sitecheck, "_site_env", lambda store, config_path: (SimpleNamespace(), SimpleNamespace())
    )
    monkeypatch.setattr(sitecheck, "_source_settings", lambda cfg, site: {"auth": {"mode": "cookie"}})
    monkeypatch.setattr(sitecheck, "site_credentials", lambda name, store=None, **kwargs: _ReadyCreds())
    monkeypatch.setattr(sitecheck, "mark_credentials_verified", lambda *a, **k: None)

    def install(source):
        monkeypatch.setattr(sitecheck, "create_source", lambda *a, **k: source)

    return store, install


def _readable_listing() -> ListingCheck:
    return ListingCheck(
        True,
        "۲ پروژه در صفحه اول پیدا شد.",
        2,
        url=SEARCH_URL,
        status=200,
        user_id=USER_ID,
        user_id_source="session",
        reason_code="listing_ok",
    )


@pytest.mark.asyncio
async def test_empty_dashboard_shell_with_a_readable_list_is_ok(wired, caplog):
    store, install = wired
    install(_FakeSource(session_ok=False, listing=_readable_listing()))

    with caplog.at_level(logging.INFO):
        check = await sitecheck.check_site(store, site="ponisha", config_path="config/config.yaml")

    assert check.ok is True
    assert check.projects == 2
    assert check.list_url == SEARCH_URL
    assert check.list_status == 200
    assert check.list_user_id == USER_ID
    assert check.list_user_id_source == "session"
    assert check.reason_code == ""
    # The account page was a shell; that alone must not be reported as a login.
    assert "وارد حساب شما شدیم" not in check.title

    log_text = caplog.text
    assert "[SITE_CHECK_COMPLETED]" in log_text
    assert "filterSkillsByUserId=4277243" in log_text  # which URL answered the question
    assert "list_status=200" in log_text
    assert "projects=2" in log_text
    assert "user_id_source=session" in log_text


@pytest.mark.asyncio
async def test_a_list_url_with_no_projects_is_reported_unreadable(wired):
    store, install = wired
    install(
        _FakeSource(
            session_ok=True,
            listing=ListingCheck(
                False,
                "صفحه لیست باز شد اما هیچ پروژه‌ای تشخیص داده نشد.",
                url=SEARCH_URL,
                status=200,
                user_id=USER_ID,
                user_id_source="session",
                reason_code="listing_empty",
            ),
        )
    )

    check = await sitecheck.check_site(store, site="ponisha", config_path="config/config.yaml")

    assert check.ok is False
    assert check.session_ok is True
    assert check.reason_code == "session_ok_listing_unreadable"
    assert check.projects == 0
    assert check.list_url == SEARCH_URL
    # The account is fine: do not send the user back to /market.
    assert "/market" not in check.message()


@pytest.mark.asyncio
async def test_api_token_with_guest_listing_is_logged_but_not_exposed_to_user(wired, caplog, monkeypatch):
    store, install = wired
    invalidated = []
    monkeypatch.setattr(
        sitecheck,
        "invalidate_credentials_verification",
        lambda target_store, name, **kwargs: invalidated.append((target_store, name, kwargs)),
    )
    install(
        _FakeSource(
            session_ok=True,
            api_token=True,
            listing=ListingCheck(
                True,
                "۲ پروژه در صفحه اول پیدا شد.",
                2,
                url=SEARCH_URL,
                status=200,
                user_id=USER_ID,
                user_id_source="session",
                reason_code="listing_ok",
                web_session_state="logged_out",
                web_session_evidence="guest_header_pair",
            ),
        )
    )

    with caplog.at_level(logging.INFO):
        check = await sitecheck.check_site(store, site="ponisha", config_path="config/config.yaml")

    assert check.ok is False
    assert check.session_ok is False
    assert check.api_session_ok is True
    assert check.reason_code == "web_session_guest"
    assert "توکن API معتبر است" in check.detail
    assert "اتصال حساب کامل تأیید نشد" in check.title
    message = check.message()
    assert "/market" in message
    assert "توکن API" not in message
    assert "guest_header_pair" not in message
    assert "web_session_guest" not in message
    assert "reason_code=web_session_guest" in caplog.text
    assert "web_session_evidence=guest_header_pair" in caplog.text
    assert invalidated == [(store, "ponisha", {"chat_id": None})]


@pytest.mark.asyncio
async def test_api_token_with_unclassified_listing_is_not_claimed_as_web_login(wired):
    store, install = wired
    install(_FakeSource(session_ok=True, api_token=True, listing=_readable_listing()))

    check = await sitecheck.check_site(store, site="ponisha", config_path="config/config.yaml")

    assert check.ok is False  # public listing readability does not prove web login
    assert check.session_ok is False
    assert check.api_session_ok is True
    assert check.web_session_state == ""
    assert "اتصال حساب کامل تأیید نشد" in check.title
    assert "توکن API" not in check.message()
    assert "وارد حساب شما شدیم" not in check.title


@pytest.mark.asyncio
async def test_the_log_never_carries_the_session_cookie(wired, caplog):
    store, install = wired
    install(_FakeSource(session_ok=True, listing=_readable_listing()))

    with caplog.at_level(logging.INFO):
        check = await sitecheck.check_site(store, site="ponisha", config_path="config/config.yaml")

    assert check.ok
    assert COOKIE_VALUE not in caplog.text
    assert "pss-at=" not in caplog.text


def test_a_page_parameter_keeps_the_profile_filter():
    second = with_page_param(SEARCH_URL, "page", 2)
    assert "filterSkillsByUserId=4277243" in second
    assert "page=2" in second


@respx.mock
async def test_check_listing_reads_the_profile_search_url_with_the_id():
    search = respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=PAGE1))
    dashboard = respx.get(DASHBOARD_URL).mock(return_value=httpx.Response(200, text=SHELL))
    source = _source(
        list={"search_url": SEARCH_URL, "max_pages": 1},
        auth={"mode": "cookie", "check_path": "/dashboard"},
    )

    result = await source.check_listing()

    assert search.called
    assert not dashboard.called  # the dashboard is not the listing
    assert result.ok is True
    assert result.projects == 2
    assert result.url == SEARCH_URL
    assert result.status == 200
    assert result.user_id == USER_ID
    assert result.user_id_source == "config"
    await source.aclose()


@respx.mock
async def test_check_listing_identifies_ponisha_guest_header():
    guest_html = PAGE1.replace(
        "<body>",
        "<body><header><a href='/users/login'>ورود</a><a href='/users/register'>ثبت‌نام</a></header>",
        1,
    )
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=guest_html))
    source = _source(list={"search_url": SEARCH_URL, "max_pages": 1})

    result = await source.check_listing()

    assert result.ok is True
    assert result.web_session_state == "logged_out"
    assert result.web_session_evidence == "guest_header_pair"
    await source.aclose()


@respx.mock
async def test_check_listing_does_not_call_the_session_when_the_url_has_the_id(monkeypatch):
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=PAGE1))
    source = _source(list={"search_url": SEARCH_URL, "max_pages": 1})

    async def forbidden():
        raise AssertionError("an id in the configured URL must not need a session")

    monkeypatch.setattr(source, "_session_user_id", forbidden)

    result = await source.check_listing()

    assert result.ok and result.user_id_source == "config"
    await source.aclose()


@respx.mock
async def test_check_listing_reports_an_empty_list_without_raising():
    respx.get(SEARCH_URL).mock(
        return_value=httpx.Response(200, text="<!doctype html><html><body><main></main></body></html>")
    )
    source = _source(list={"search_url": SEARCH_URL, "max_pages": 1})

    result = await source.check_listing()

    assert result.ok is False
    assert result.projects == 0
    assert result.reason_code == "listing_empty"
    assert result.url == SEARCH_URL and result.status == 200
    await source.aclose()


@respx.mock
async def test_a_list_redirect_to_login_is_named_not_guessed():
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(302, headers={"location": "/users/login"}))
    respx.get("https://ponisha.ir/users/login").mock(return_value=httpx.Response(200, text="login"))
    source = _source(list={"search_url": SEARCH_URL, "max_pages": 1})

    result = await source.check_listing()

    assert result.ok is False
    assert result.reason_code == "listing_login_redirect"
    assert "ورود" in result.detail
    await source.aclose()


@respx.mock
async def test_healthcheck_uses_the_very_same_list_check():
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=PAGE1))
    source = _source(list={"search_url": SEARCH_URL, "max_pages": 1})

    ok, detail = await source.healthcheck()

    assert ok is True and "2 پروژه" in detail
    await source.aclose()


def test_secret_like_parameters_are_dropped_from_the_logged_url():
    url = "https://ponisha.ir/search/projects?filterSkillsByUserId=4277243&access_token=SECRET#x"
    cleaned = sitecheck._public_list_url(url)

    assert "filterSkillsByUserId=4277243" in cleaned
    assert "SECRET" not in cleaned
    assert "#" not in cleaned
