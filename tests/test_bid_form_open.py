"""Two measured facts from real run re4056a (2026-12-13, project 765797).

1. The guest project page contains «خروج» twice — both inside the word «خروجی»
   in another project's description. A substring search called the page signed
   in, so the bot went on to a modal that only an account can open.

2. Ponisha is Next.js + MUI: the fetched HTML has no ``<form>``, ``<input>`` or
   ``<textarea>`` at all. The proposal dialog exists only after React runs, so a
   static snapshot can never show it.

These tests pin the fixes: a whole-control session check, the dialog opened and
read in the real browser, ``form_not_opened`` when the click does nothing, and
no learning rounds for either failure.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

# The optional `browser` extra; CI installs only `.[dev]`, so skip instead of failing.
pytest.importorskip("playwright.async_api")

from bidpilot.models import SubmissionResult, SubmissionStatus
from bidpilot.sitepath.manager import SitePathManager, legacy_failure_is_structural
from bidpilot.sitepath.store import PlaybookStore
from bidpilot.sources import browser_submit as bs
from bidpilot.sources import trigger_submit
from bidpilot.sources.ponisha.adapter import load_default_settings
from bidpilot.sources.ponisha.profile import PROFILE
from bidpilot.sources.ponisha.session import session_state

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures"
GUEST = (FIXTURES / "ponisha_project_guest_related.html").read_text(encoding="utf-8")
MEMBER = (FIXTURES / "ponisha_project_member.html").read_text(encoding="utf-8")
DIALOG = (FIXTURES / "ponisha_proposal_dialog.html").read_text(encoding="utf-8")
SETTINGS = load_default_settings()
PROJECT_URL = "https://ponisha.ir/project/765797/demo"
DESCRIPTION = "سلام، این پروژه را با تجربه‌ی کافی انجام می‌دهم و زمان‌بندی روشنی دارم."


# --------------------------------------------------------- cause 1: «خروجی»
def test_a_guest_page_with_the_word_khorooji_is_logged_out():
    # The trap is real: the raw text does contain «خروج».
    assert "خروج" in GUEST

    state = session_state(GUEST, SETTINGS["auth"])

    assert state["state"] == "logged_out"
    assert state["evidence"].startswith("guest_header_pair")


def test_a_logout_word_in_a_project_description_is_not_login_evidence():
    without_header = re.sub(r"<header>.*?</header>", "", GUEST, flags=re.S)
    assert "خروجی" in without_header

    state = session_state(without_header, SETTINGS["auth"])

    assert state["state"] != "logged_in"
    assert state["state"] in {"logged_out", "unknown"}


def test_a_logout_control_in_the_header_is_login_evidence():
    state = session_state(MEMBER, SETTINGS["auth"])

    assert state["state"] == "logged_in"
    assert state["evidence"].startswith("control:")


def test_a_logout_link_in_the_header_is_login_evidence():
    page = MEMBER.replace('<button type="button">خروج از حساب</button>', '<a href="/users/logout">حساب</a>')

    state = session_state(page, {"logged_in_markers": ["امکان ورود نیست"]})

    assert state["state"] == "logged_in"
    assert state["evidence"].startswith("logout_link:")


def test_the_dialog_containers_come_from_the_site_config():
    form = PROFILE.form_dict()

    assert form["dialog_selectors"]
    assert "[role='dialog']" in form["dialog_selectors"]


# ------------------------------------------------- cause 2: the real dialog
class _Locator:
    def __init__(self, page: _Page, selector: str) -> None:
        self.page = page
        self.selector = selector

    @property
    def first(self) -> _Locator:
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


class _Page:
    """A member project page whose dialog only appears after the trigger click."""

    def __init__(self, *, opens_dialog: bool) -> None:
        self.opens_dialog = opens_dialog
        self.clicks: list[str] = []
        self.fills: list[tuple[str, str]] = []
        self.url = PROJECT_URL

    def set_default_timeout(self, *_args, **_kwargs) -> None:
        return None

    async def goto(self, *_args, **_kwargs):
        return SimpleNamespace(status=200)

    async def reload(self, **_kwargs):
        return SimpleNamespace(status=200)

    async def content(self) -> str:
        opened = "data-bidpilot-trigger='open'" in str(self.clicks)
        return DIALOG if (self.opens_dialog and opened) else MEMBER

    async def title(self) -> str:
        return "تبدیل سایت موجود به اپلیکیشن | پونیشا"

    async def evaluate(self, script, *_args, **_kwargs):
        if "near_trigger" in script:
            opened = self.opens_dialog and "data-bidpilot-trigger='open'" in str(self.clicks)
            return {
                "url": "/project/765797",
                "dialogs": 1 if opened else 0,
                "trigger_found": True,
                "forms": 1 if opened else 0,
                "textareas": 1 if opened else 0,
                "inputs": 3 if opened else 0,
                "buttons": ["ارسال پیشنهاد"],
                "links": [],
                "near_trigger": "ارسال پیشنهاد",
            }
        if "data-bidpilot-trigger" in script:
            return {"found": True, "kind": "text", "label": "ارسال پیشنهاد"}
        if "data-bidpilot-field" in script:
            if not (self.opens_dialog and "data-bidpilot-trigger='open'" in str(self.clicks)):
                return {"amount": False, "days": False, "description": False, "submit": False}
            return {
                "amount": True,
                "days": True,
                "description": True,
                "submit": True,
                "cancel": True,
                "featured": True,
                "payments": 1,
                "names": ["amount", "days", "description", "payments"],
            }
        return {}

    def locator(self, selector: str) -> _Locator:
        return _Locator(self, selector)


class _Context:
    def __init__(self, page: _Page) -> None:
        self.page = page

    async def add_cookies(self, *_args, **_kwargs) -> None:
        return None

    async def new_page(self) -> _Page:
        return self.page


class _Browser:
    def __init__(self, page: _Page) -> None:
        self.page = page

    async def new_context(self, **_kwargs) -> _Context:
        return _Context(self.page)

    async def close(self) -> None:
        return None


class _Playwright:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class _Slot:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


async def _noop(*_args, **_kwargs):
    return None


async def _immediate(value):
    return value


@pytest.fixture()
def browser(monkeypatch):
    def build(*, opens_dialog: bool) -> _Page:
        page = _Page(opens_dialog=opens_dialog)
        import playwright.async_api as playwright_api

        async def _fill_input(target, _control, name, value):
            target.fills.append((name, value))

        async def _fill_message(_page, target, _control, value):
            target.fills.append(("description", value))

        monkeypatch.setattr(playwright_api, "async_playwright", lambda: _Playwright())
        monkeypatch.setattr(bs, "browser_slot", lambda: _Slot())
        monkeypatch.setattr(bs, "launch_browser", lambda _pw: _immediate(_Browser(page)))
        monkeypatch.setattr(bs, "_block_page_noise", _noop)
        monkeypatch.setattr(bs, "_settle_page", _noop)
        monkeypatch.setattr(bs, "_site_limit", lambda *_a, **_k: _immediate(("", False)))
        monkeypatch.setattr(bs, "_browser_cookies", lambda *_a, **_k: [])
        monkeypatch.setattr(bs, "_visible_notices", lambda *_a, **_k: _immediate([]))
        monkeypatch.setattr(bs, "_human_fill_input", _fill_input)
        monkeypatch.setattr(bs, "_human_fill_message", _fill_message)
        return page

    return build


def _arguments(**overrides):
    values = {
        "source_name": "ponisha",
        "page_url": PROJECT_URL,
        "base_url": "https://ponisha.ir",
        "cookies": {"pss-at": "fixture"},
        "project_id": "765797",
        "amount": 7_000_000,
        "days": 21,
        "description": DESCRIPTION,
        "dry_run": True,
        "form_spec": PROFILE.form_dict(),
        "auth_cfg": SETTINGS["auth"],
        "session_state": PROFILE.session_state,
        "title_cleaner": PROFILE.clean_title,
    }
    values.update(overrides)
    return values


@pytest.mark.asyncio
async def test_the_member_page_opens_the_dialog_and_fills_it(browser, caplog):
    page = browser(opens_dialog=True)
    caplog.set_level(logging.INFO)

    result = await trigger_submit.submit_proposal_modal(**_arguments())

    assert result.status is SubmissionStatus.DRY_RUN
    assert ("amount", "7000000") in page.fills
    assert ("days", "21") in page.fills
    assert ("description", DESCRIPTION) in page.fills
    assert "[data-bidpilot-field='cancel']" in page.clicks
    assert "[data-bidpilot-field='submit']" not in page.clicks
    assert "[BID][FORM-OPEN]" in caplog.text and "dialog=open" in caplog.text
    assert "'amount'" in caplog.text and "'description'" in caplog.text
    assert result.payload_debug["cancelled"] is True


@pytest.mark.asyncio
async def test_a_click_that_opens_no_dialog_reports_form_not_opened(browser, caplog):
    page = browser(opens_dialog=False)
    caplog.set_level(logging.INFO)

    result = await trigger_submit.submit_proposal_modal(**_arguments())

    assert page.fills == []
    assert result.status is SubmissionStatus.FAILED
    assert result.payload_debug["reason_code"] == "form_not_opened"
    assert result.payload_debug["path_problem"] is False
    assert result.payload_debug["dialogs"] == 0
    assert result.payload_debug["url_after"] == "/project/765797"
    assert "[BID][FORM-NOT-OPENED]" in caplog.text
    assert "dialogs=0" in caplog.text
    assert "FORM-FIELDS-MISSING" not in caplog.text
    assert "FORM-OPEN] source=ponisha" not in caplog.text


def _form_not_opened() -> SubmissionResult:
    return SubmissionResult(
        status=SubmissionStatus.FAILED,
        message="بعد از کلیک «ارسال پیشنهاد» پنجرهٔ فرم در صفحه باز نشد؛ فرم را جاوااسکریپت می‌سازد.",
        payload_debug={
            "reason_code": "form_not_opened",
            "path_problem": False,
            "dialogs": 0,
        },
    )


def test_form_not_opened_never_counts_as_a_broken_path():
    assert legacy_failure_is_structural(_form_not_opened()) is False


def test_form_not_opened_never_starts_a_learning_round(tmp_path, caplog):
    import asyncio

    caplog.set_level(logging.INFO, logger="bidpilot.sitepath.manager")
    calls = {"learn": 0}

    async def learner(**_kwargs):  # pragma: no cover - must not run
        calls["learn"] += 1
        raise AssertionError("learning must not start when the dialog cannot open")

    async def legacy():
        return _form_not_opened()

    manager = SitePathManager(PlaybookStore(tmp_path), learner=learner)
    result = asyncio.run(
        manager.submit(
            site="ponisha",
            legacy=legacy,
            llm_factory=lambda: object(),
            run_kwargs={},
            learn_kwargs={},
        )
    )

    assert result.payload_debug["reason_code"] == "form_not_opened"
    assert calls["learn"] == 0
    assert "learning skipped" in caplog.text and "form_not_opened" in caplog.text
    assert "form_not_opened" in manager.last_learn_reason["ponisha"]
