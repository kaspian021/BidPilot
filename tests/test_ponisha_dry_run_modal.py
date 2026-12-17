"""Dry run fills the real proposal form and closes it with «لغو».

The submit button (`ثبت پیشنهاد`) must never be clicked in a dry run. This test
drives `submit_proposal_modal` with a fake Playwright page that records every
click, so the assertion is about the code's actual behaviour, not a mock of the
submit decision.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

# The optional `browser` extra; CI installs only `.[dev]`, so skip instead of failing.
pytest.importorskip("playwright.async_api")

from bidpilot.models import SubmissionStatus
from bidpilot.sources import browser_submit as bs
from bidpilot.sources import trigger_submit
from bidpilot.sources.ponisha.proposal_page import FORM_SPEC

ROOT = Path(__file__).resolve().parents[1]
TRIGGER_PAGE = (ROOT / "tests/fixtures/ponisha_proposal_trigger.html").read_text(encoding="utf-8")
PROJECT_URL = "https://ponisha.ir/project/765964/fixture"
DESCRIPTION = "سلام، این پروژه را با تجربه‌ی کافی انجام می‌دهم و زمان‌بندی روشنی دارم."


class FakeLocator:
    def __init__(self, page: FakePage, selector: str) -> None:
        self.page = page
        self.selector = selector

    @property
    def first(self) -> FakeLocator:
        return self

    async def count(self) -> int:
        return 1

    async def wait_for(self, **kwargs) -> None:
        return None

    async def click(self, **kwargs) -> None:
        self.page.clicks.append(self.selector)

    async def is_enabled(self) -> bool:
        return True

    async def is_checked(self) -> bool:
        return False

    async def check(self, **kwargs) -> None:
        self.page.clicks.append(self.selector + "#check")


class FakePage:
    def __init__(self) -> None:
        self.clicks: list[str] = []
        self.url = PROJECT_URL

    def set_default_timeout(self, *_args, **_kwargs) -> None:
        return None

    async def goto(self, *_args, **_kwargs):
        return SimpleNamespace(status=200)

    async def content(self) -> str:
        return TRIGGER_PAGE

    async def evaluate(self, script, *_args, **_kwargs):
        # The live trigger search runs before the modal exists.
        if "data-bidpilot-trigger" in script:
            return {"found": True, "kind": "text", "label": "ارسال پیشنهاد"}
        return {"amount": True, "days": True, "description": True, "submit": True, "cancel": True}

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)


class FakeContext:
    def __init__(self, page: FakePage) -> None:
        self.page = page

    async def add_cookies(self, *_args, **_kwargs) -> None:
        return None

    async def new_page(self) -> FakePage:
        return self.page


class FakeBrowser:
    def __init__(self, page: FakePage) -> None:
        self.page = page
        self.closed = False

    async def new_context(self, **_kwargs) -> FakeContext:
        return FakeContext(self.page)

    async def close(self) -> None:
        self.closed = True


class FakeSlot:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class FakePlaywright:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


@pytest.fixture()
def fake_browser(monkeypatch):
    page = FakePage()
    browser = FakeBrowser(page)
    import playwright.async_api as playwright_api

    monkeypatch.setattr(playwright_api, "async_playwright", lambda: FakePlaywright())
    monkeypatch.setattr(bs, "browser_slot", lambda: FakeSlot())
    monkeypatch.setattr(bs, "launch_browser", lambda _pw: _immediate(browser))
    monkeypatch.setattr(bs, "_block_page_noise", _noop)
    monkeypatch.setattr(bs, "_settle_page", _noop)
    monkeypatch.setattr(bs, "_site_limit", _no_limit)
    monkeypatch.setattr(bs, "_browser_cookies", lambda cookies, base_url: [])
    monkeypatch.setattr(bs, "_human_fill_input", _noop)
    monkeypatch.setattr(bs, "_human_fill_message", _noop)
    monkeypatch.setattr(bs, "_visible_notices", _no_notices)
    return page, browser


async def _noop(*_args, **_kwargs):
    return None


async def _no_limit(*_args, **_kwargs):
    return "", False


async def _no_notices(*_args, **_kwargs):
    return []


async def _immediate(value):
    return value


async def test_dry_run_fills_the_form_and_never_clicks_submit(fake_browser):
    page, browser = fake_browser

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
        form_spec=FORM_SPEC.as_dict(),
    )

    assert result.status is SubmissionStatus.DRY_RUN
    submit_clicks = [click for click in page.clicks if click == "[data-bidpilot-field='submit']"]
    assert submit_clicks == []
    assert "[data-bidpilot-field='cancel']" in page.clicks
    assert result.payload_debug.get("amount") == 7_000_000
    assert result.payload_debug.get("days") == 21
    assert result.payload_debug.get("cancelled") is True
    assert browser.closed is True


async def test_dry_run_does_not_touch_the_featured_checkbox_by_default(fake_browser):
    page, _browser = fake_browser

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
        form_spec=FORM_SPEC.as_dict(),
        featured=False,
        milestones=False,
    )

    assert result.status is SubmissionStatus.DRY_RUN
    assert not any(click.endswith("#check") for click in page.clicks)
    assert result.payload_debug.get("featured") is False
