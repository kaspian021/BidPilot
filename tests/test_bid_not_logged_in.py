"""A guest project page must never be diagnosed as a broken form.

Real run (run=rad5c6b): the browser was logged out, the public page still had
the «ارسال پیشنهاد» button, the click opened nothing, and the bot spent six
learning rounds on selectors — then reported a generic failure. These tests
pin the new behaviour: say ``not_logged_in``, do not learn, and never log
``FORM-FIELDS-MISSING`` for a guest page.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

# The optional `browser` extra; CI installs only `.[dev]`, so skip instead of failing.
pytest.importorskip("playwright.async_api")

from bidpilot.models import Project, Proposal, SubmissionStatus
from bidpilot.sitepath.manager import legacy_failure_is_structural
from bidpilot.sources import browser_submit as bs
from bidpilot.sources import html_market, trigger_submit
from bidpilot.sources.html_parser import find_bid_form
from bidpilot.sources.ponisha.adapter import PonishaSource, load_default_settings
from bidpilot.sources.ponisha.profile import PROFILE
from bidpilot.sources.ponisha.session import session_state

ROOT = Path(__file__).resolve().parents[1]
LOGGED_OUT = (ROOT / "tests/fixtures/ponisha_project_logged_out.html").read_text(encoding="utf-8")
LOGGED_IN = (ROOT / "tests/fixtures/ponisha_project_logged_in.html").read_text(encoding="utf-8")
SETTINGS = load_default_settings()
PROJECT_URL = "https://ponisha.ir/project/765964/demo"
DESCRIPTION = "سلام، این پروژه را با تجربه‌ی کافی انجام می‌دهم و زمان‌بندی روشنی دارم."


def _project(**overrides) -> Project:
    data = {
        "source": "ponisha",
        "external_id": "765964",
        "title": "تبدیل سایت موجود به اپلیکیشن",
        "url": PROJECT_URL,
    }
    data.update(overrides)
    return Project(**data)


# --------------------------------------------------------------- the evidence
def test_the_guest_page_is_detected_by_its_login_controls():
    state = session_state(LOGGED_OUT, SETTINGS["auth"])

    assert state["state"] == "logged_out"
    assert state["evidence"].startswith(("login_link", "guest_header_pair"))


def test_the_member_page_is_detected_by_an_account_marker():
    state = session_state(LOGGED_IN, SETTINGS["auth"])

    assert state["state"] == "logged_in"
    assert "پروفایل من" in state["evidence"] or "خروج" in state["evidence"]


def test_a_page_with_no_evidence_stays_unknown():
    state = session_state("<html><body><p>hello</p></body></html>", {})

    assert state["state"] == "unknown"
    assert PROFILE.session_state("<html><body><p>hello</p></body></html>", {})["state"] == "unknown"


def test_a_single_string_login_path_never_matches_every_link():
    # Regression: the config held `login_path: "/login"` as a plain string;
    # iterating it yields characters, and "/" alone flagged EVERY page with
    # any link as logged_out (the live bug: evidence=login_link:/users/signup).
    page = '<html><body><a href="/project/765964">پروژه</a></body></html>'

    state = session_state(page, {"login_path": "/login"})

    assert state["state"] == "unknown"


def test_a_real_login_link_is_still_detected_with_a_string_login_path():
    page = '<html><body><a href="/users/login">ورود</a></body></html>'

    state = session_state(page, {"login_path": "/login"})

    assert state["state"] == "logged_out"
    assert state["evidence"].startswith("login_link")


def test_a_logout_link_outside_the_header_is_login_evidence():
    # Account dropdowns may be rendered into <body>, outside <header>/<nav>
    # — the header-scoped control scan alone missed them (the live ponisha
    # homepage stayed `unknown` forever). Logout hrefs are matched by path.
    page = (
        '<html><body><header><a href="/">خانه</a></header>'
        '<div class="dropdown"><a href="/users/logout">خروج</a></div></body></html>'
    )

    state = session_state(page, SETTINGS["auth"])

    assert state["state"] == "logged_in"
    assert state["evidence"].startswith("logout_link:")


# ------------------------------------------------------- the built-in flow
class _Response:
    def __init__(self, text: str) -> None:
        self.status_code = 200
        self.text = text
        self.url = PROJECT_URL
        self.headers = {"content-type": "text/html"}


class _Cookies:
    def set(self, *_args, **_kwargs) -> None:
        pass


class _Client:
    def __init__(self, text: str) -> None:
        self.cookies = _Cookies()
        self.text = text
        self.gets = 0

    async def get(self, *_args, **_kwargs):
        self.gets += 1
        return _Response(self.text)


def _source(client: _Client) -> PonishaSource:
    source = object.__new__(PonishaSource)
    source.name = "ponisha"
    source.settings = SETTINGS
    source.config = SimpleNamespace(runtime=SimpleNamespace(user_agent=""), data_dir="", profile=None)
    source.credentials_present = lambda: True

    async def _client():
        return client

    source.client = _client
    return source


@pytest.mark.asyncio
async def test_a_logged_out_page_fails_fast_and_never_opens_the_modal(monkeypatch, caplog):
    async def boom(**_kwargs):  # pragma: no cover - must not run
        raise AssertionError("the modal must not open for a guest page")

    monkeypatch.setattr(html_market, "submit_proposal_modal", boom)
    caplog.set_level(logging.INFO)
    client = _Client(LOGGED_OUT)

    result = await html_market.HtmlMarketSource._submit_bid_builtin(
        _source(client), _project(), Proposal(text=DESCRIPTION, generated_by="test"), 12_000_000, 10
    )

    assert result.status is SubmissionStatus.FAILED
    assert result.payload_debug["reason_code"] == "web_session_guest"
    assert result.payload_debug["auth_state"] == "logged_out"
    assert result.payload_debug["path_problem"] is False
    assert client.gets == 2  # one load, exactly one reload
    assert "[BID][AUTH] source=ponisha id=765964 state=logged_out" in caplog.text
    assert "where=reload" in caplog.text
    assert "FORM-FIELDS-MISSING" not in caplog.text


@pytest.mark.asyncio
async def test_an_unclassified_ponisha_page_fails_closed_before_opening_the_proposal_form(monkeypatch):
    async def boom(**_kwargs):  # pragma: no cover - must not run
        raise AssertionError("an unverified web session must not open the modal")

    monkeypatch.setattr(html_market, "submit_proposal_modal", boom)
    client = _Client("<html><body><main>Public project</main></body></html>")

    result = await html_market.HtmlMarketSource._submit_bid_builtin(
        _source(client), _project(), Proposal(text=DESCRIPTION, generated_by="test"), 12_000_000, 10
    )

    assert result.status is SubmissionStatus.FAILED
    assert result.payload_debug["reason_code"] == "web_session_unproven"
    assert result.payload_debug["auth_state"] == "unknown"
    assert client.gets == 2  # one load and one evidence refresh; no form submission


def test_a_logged_in_fixture_has_the_bid_form_the_core_expects():
    form, payload = find_bid_form(LOGGED_IN, SETTINGS["bid"])

    assert form is not None
    assert {"amount", "days", "description"} <= set(payload)
    assert PROFILE.session_state(LOGGED_IN, SETTINGS["auth"])["state"] == "logged_in"


# ------------------------------------------------------------ the playbook
def test_not_logged_in_is_never_a_structural_path_problem():
    from bidpilot.models import SubmissionResult

    result = SubmissionResult(
        status=SubmissionStatus.FAILED,
        message="صفحه پروژه در حالت مهمان (بدون نشست) باز شد؛ فرم پیشنهاد فقط برای کاربر واردشده باز می‌شود.",
        payload_debug={"reason_code": "not_logged_in", "path_problem": False},
    )

    assert legacy_failure_is_structural(result) is False


# ---------------------------------------------------------- the browser flow
class _FakeLocator:
    def __init__(self, page: _FakePage, selector: str) -> None:
        self.page = page
        self.selector = selector

    @property
    def first(self) -> _FakeLocator:
        return self

    async def wait_for(self, **_kwargs) -> None:
        return None

    async def click(self, **_kwargs) -> None:
        self.page.clicks.append(self.selector)

    async def is_enabled(self) -> bool:
        return True

    async def is_checked(self) -> bool:
        return False

    async def check(self, **_kwargs) -> None:
        self.page.clicks.append(self.selector + "#check")


class _FakePage:
    def __init__(self, html: str, *, fields: bool) -> None:
        self.html = html
        self.fields = fields
        self.clicks: list[str] = []
        self.reloads = 0
        self.url = PROJECT_URL

    def set_default_timeout(self, *_args, **_kwargs) -> None:
        return None

    async def goto(self, *_args, **_kwargs):
        return SimpleNamespace(status=200)

    async def reload(self, **_kwargs):
        self.reloads += 1
        return SimpleNamespace(status=200)

    async def content(self) -> str:
        return self.html

    async def title(self) -> str:
        return "تبدیل سایت موجود به اپلیکیشن | ثبت شده در دسته بندی برنامه‌نویسی | پونیشا"

    async def evaluate(self, script, *_args, **_kwargs):
        if "data-bidpilot-trigger" in script:
            return {"found": True, "kind": "text", "label": "ارسال پیشنهاد"}
        if "data-bidpilot-field" in script:
            if not self.fields:
                return {}
            return {
                "amount": True,
                "days": True,
                "description": True,
                "submit": True,
                "cancel": True,
            }
        return {"url": "/project/765964", "forms": 0, "textareas": 0, "inputs": 0, "buttons": [], "links": []}

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)


class _FakeContext:
    def __init__(self, page: _FakePage) -> None:
        self.page = page

    async def add_cookies(self, *_args, **_kwargs) -> None:
        return None

    async def new_page(self) -> _FakePage:
        return self.page


class _FakeBrowser:
    def __init__(self, page: _FakePage) -> None:
        self.page = page

    async def new_context(self, **_kwargs) -> _FakeContext:
        return _FakeContext(self.page)

    async def close(self) -> None:
        return None


class _FakePlaywright:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


async def _noop(*_args, **_kwargs):
    return None


async def _no_limit(*_args, **_kwargs):
    return "", False


async def _no_notices(*_args, **_kwargs):
    return []


async def _immediate(value):
    return value


@pytest.fixture()
def fake_browser(monkeypatch):
    def build(html: str, *, fields: bool):
        page = _FakePage(html, fields=fields)
        browser = _FakeBrowser(page)
        import playwright.async_api as playwright_api

        monkeypatch.setattr(playwright_api, "async_playwright", lambda: _FakePlaywright())
        monkeypatch.setattr(bs, "browser_slot", lambda: _context())
        monkeypatch.setattr(bs, "launch_browser", lambda _pw: _immediate(browser))
        monkeypatch.setattr(bs, "_block_page_noise", _noop)
        monkeypatch.setattr(bs, "_settle_page", _noop)
        monkeypatch.setattr(bs, "_site_limit", _no_limit)
        monkeypatch.setattr(bs, "_browser_cookies", lambda cookies, base_url: [])
        monkeypatch.setattr(bs, "_human_fill_input", _noop)
        monkeypatch.setattr(bs, "_human_fill_message", _noop)
        monkeypatch.setattr(bs, "_visible_notices", _no_notices)
        return page

    return build


class _context:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


@pytest.mark.asyncio
async def test_the_modal_stops_at_the_guest_page_before_learning(fake_browser, caplog):
    page = fake_browser(LOGGED_OUT, fields=False)
    caplog.set_level(logging.INFO)

    result = await trigger_submit.submit_proposal_modal(
        source_name="ponisha",
        page_url=PROJECT_URL,
        base_url="https://ponisha.ir",
        cookies={"pss-at": "fixture"},
        project_id="765964",
        amount=7_000_000,
        days=21,
        description=DESCRIPTION,
        dry_run=True,
        form_spec=PROFILE.form_dict(),
        auth_cfg=SETTINGS["auth"],
        session_state=PROFILE.session_state,
        title_cleaner=PROFILE.clean_title,
    )

    assert result.status is SubmissionStatus.FAILED
    assert result.payload_debug["reason_code"] == "not_logged_in"
    assert result.payload_debug["path_problem"] is False
    assert page.reloads == 1
    assert "data-bidpilot-trigger='open'" not in str(page.clicks)
    assert "FORM-FIELDS-MISSING" not in caplog.text
    assert "[BID][AUTH] source=ponisha id=765964 state=logged_out" in caplog.text


@pytest.mark.asyncio
async def test_after_the_click_the_auth_check_explains_the_missing_fields(fake_browser, caplog):
    page = fake_browser(LOGGED_IN, fields=False)
    caplog.set_level(logging.INFO)
    answers = [
        {"state": "logged_in", "evidence": "marker:خروج"},
        {"state": "logged_out", "evidence": "login_link"},
    ]
    seen: list[str] = []

    def state_hook(html, settings=None):
        state = answers[min(len(seen), len(answers) - 1)]
        seen.append(state["state"])
        return state

    result = await trigger_submit.submit_proposal_modal(
        source_name="ponisha",
        page_url=PROJECT_URL,
        base_url="https://ponisha.ir",
        cookies={"pss-at": "fixture"},
        project_id="765964",
        amount=7_000_000,
        days=21,
        description=DESCRIPTION,
        dry_run=True,
        form_spec=PROFILE.form_dict(),
        auth_cfg=SETTINGS["auth"],
        session_state=state_hook,
    )

    assert result.status is SubmissionStatus.FAILED
    assert result.payload_debug["reason_code"] == "not_logged_in"
    assert "[BID][AUTH]" in caplog.text and "where=after_click" in caplog.text
    assert "FORM-FIELDS-MISSING" not in caplog.text
    assert page.clicks  # the trigger was clicked; the auth check decided after it


@pytest.mark.asyncio
async def test_a_logged_in_fixture_fills_the_form_and_never_clicks_submit(fake_browser):
    page = fake_browser(LOGGED_IN, fields=True)

    result = await trigger_submit.submit_proposal_modal(
        source_name="ponisha",
        page_url=PROJECT_URL,
        base_url="https://ponisha.ir",
        cookies={"pss-at": "fixture"},
        project_id="765964",
        amount=7_000_000,
        days=21,
        description=DESCRIPTION,
        dry_run=True,
        form_spec=PROFILE.form_dict(),
        auth_cfg=SETTINGS["auth"],
        session_state=PROFILE.session_state,
        title_cleaner=PROFILE.clean_title,
    )

    assert result.status is SubmissionStatus.DRY_RUN
    assert "[data-bidpilot-field='cancel']" in page.clicks
    assert "[data-bidpilot-field='submit']" not in page.clicks


# ------------------------------------------------------------- the title
def test_the_title_is_cleaned_on_the_form_not_found_path(caplog):
    caplog.set_level(logging.WARNING, logger="bidpilot.sources.html_parser")

    form, _payload = find_bid_form(LOGGED_OUT, SETTINGS["bid"], title_cleaner=PROFILE.clean_title)

    assert form is None
    logged = [record.getMessage() for record in caplog.records if "FORM-NOT-FOUND" in record.getMessage()]
    assert logged, "the not-found path must still explain itself"
    assert "ثبت شده در دسته بندی" not in logged[0]
    assert "'تبدیل سایت موجود به اپلیکیشن'" in logged[0]
