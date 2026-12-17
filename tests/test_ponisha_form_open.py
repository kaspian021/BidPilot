"""The four defects from the real Ponisha run (dry run, no proposal sent).

* the proposal form is a modal: it exists only after the «ارسال پیشنهاد» click;
* the project title arrives with a breadcrumb sentence around it;
* the description must never come from the «آخرین پروژه های» block;
* the model's text may carry contact details, and short answers waste calls.
"""

from __future__ import annotations

import copy
from pathlib import Path
from types import SimpleNamespace

import pytest

# The optional `browser` extra; CI installs only `.[dev]`, so skip instead of failing.
pytest.importorskip("playwright.async_api")
import yaml

from bidpilot.config import AppConfig
from bidpilot.identity import enforce_identity
from bidpilot.models import Project, SubmissionStatus
from bidpilot.proposals.generator import (
    ProposalError,
    ProposalGenerator,
    sanitize_llm_text,
)
from bidpilot.proposals.plan import ProposalPlan, ProposalSettings, validate_plan
from bidpilot.sources import browser_submit as bs
from bidpilot.sources import trigger_submit
from bidpilot.sources.html_parser import find_bid_form
from bidpilot.sources.ponisha.profile import PROFILE
from bidpilot.sources.ponisha.proposal_page import FORM_SPEC
from bidpilot.sources.ponisha.text_rules import clean_project_title, strip_contact_details

ROOT = Path(__file__).resolve().parents[1]
PONISHA = yaml.safe_load((ROOT / "src/bidpilot/sources/ponisha/config.yaml").read_text(encoding="utf-8"))
DETAIL = PONISHA["detail"]
BID = PONISHA["bid"]
MODAL_PAGE = (ROOT / "tests/fixtures/ponisha_proposal_modal.html").read_text(encoding="utf-8")
RELATED_PAGE = (ROOT / "tests/fixtures/ponisha_project_related_block.html").read_text(encoding="utf-8")

PROJECT_URL = "https://ponisha.ir/project/765797/fixture"
TITLE = "پیاده‌سازی راهکار خودکار مدیریت محصولات و قیمت سایت .NET"
BREADCRUMB_TITLE = f"پروژه {TITLE} ثبت شده در دسته بندی استخدام توسعه نرم‌افزار و آی‌تی پونیشا"
DESCRIPTION = "سلام، این پروژه را با تجربه‌ی کافی انجام می‌دهم و زمان‌بندی روشنی دارم."


def _project(**overrides) -> Project:
    data = {
        "source": "ponisha",
        "external_id": "765797",
        "title": "عنوان آزمایشی",
        "url": PROJECT_URL,
    }
    data.update(overrides)
    return Project(**data)


# ------------------------------------------------------- 1) the form after a click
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
        if self.selector == "[data-bidpilot-trigger='open']":
            self.page.opened = True

    async def is_enabled(self) -> bool:
        return True

    async def is_checked(self) -> bool:
        return False

    async def check(self, **kwargs) -> None:
        self.page.clicks.append(self.selector + "#check")


class FakePage:
    """A page whose modal fields exist only after the trigger click."""

    def __init__(self, *, has_trigger: bool = True) -> None:
        self.has_trigger = has_trigger
        self.opened = False
        self.clicks: list[str] = []
        self.url = PROJECT_URL

    def set_default_timeout(self, *_args, **_kwargs) -> None:
        return None

    async def goto(self, *_args, **_kwargs):
        return SimpleNamespace(status=200)

    async def content(self) -> str:
        return MODAL_PAGE

    async def title(self) -> str:
        return "پروژه"

    async def evaluate(self, script, *_args, **_kwargs):
        if "pick(" in script:  # page diagnostics; it also mentions the trigger
            return {
                "url": "/project/765797",
                "dialogs": 0,
                "forms": 0,
                "textareas": 0,
                "inputs": 0,
                "buttons": ["ارسال پیشنهاد"],
                "links": [],
            }
        if "data-bidpilot-trigger" in script:
            if not self.has_trigger:
                return {"found": False}
            return {"found": True, "kind": "text", "label": "ارسال پیشنهاد"}
        if "found.amount" in script:
            if not self.opened:
                # Before the click the Next.js page has no fields at all.
                return {}
            return {
                "amount": True,
                "days": True,
                "description": True,
                "submit": True,
                "cancel": True,
                "payments": 0,
                "names": ["amount", "days", "description"],
            }
        return {}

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

    async def new_context(self, **_kwargs) -> FakeContext:
        return FakeContext(self.page)

    async def close(self) -> None:
        return None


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


async def _noop(*_args, **_kwargs):
    return None


async def _no_limit(*_args, **_kwargs):
    return "", False


async def _immediate(value):
    return value


@pytest.fixture()
def fake_browser(monkeypatch):
    def build(page: FakePage):
        import playwright.async_api as playwright_api

        monkeypatch.setattr(playwright_api, "async_playwright", lambda: FakePlaywright())
        monkeypatch.setattr(bs, "browser_slot", lambda: FakeSlot())
        monkeypatch.setattr(bs, "launch_browser", lambda _pw: _immediate(FakeBrowser(page)))
        monkeypatch.setattr(bs, "_block_page_noise", _noop)
        monkeypatch.setattr(bs, "_settle_page", _noop)
        monkeypatch.setattr(bs, "_site_limit", _no_limit)
        monkeypatch.setattr(bs, "_browser_cookies", lambda cookies, base_url: [])
        monkeypatch.setattr(bs, "_human_fill_input", _noop)
        monkeypatch.setattr(bs, "_human_fill_message", _noop)
        monkeypatch.setattr(bs, "_visible_notices", _noop_list)
        return page

    return build


async def _noop_list(*_args, **_kwargs):
    return []


async def test_the_form_fields_are_found_only_after_the_trigger_click(fake_browser):
    page = fake_browser(FakePage())

    result = await trigger_submit.submit_proposal_modal(
        source_name="ponisha",
        page_url=PROJECT_URL,
        base_url="https://ponisha.ir",
        cookies={"pss-at": "fixture"},
        project_id="765797",
        amount=9_000_000,
        days=14,
        description=DESCRIPTION,
        dry_run=True,
        form_spec=FORM_SPEC.as_dict(),
    )

    assert result.status is SubmissionStatus.DRY_RUN
    assert "[data-bidpilot-trigger='open']" in page.clicks
    assert result.payload_debug["trigger"] == "text"
    # The dry run closes the modal and never clicks the submit button.
    assert result.payload_debug["cancelled"] is True
    assert "[data-bidpilot-field='submit']" not in page.clicks


async def test_a_page_without_the_trigger_has_a_clear_reason_code(fake_browser):
    fake_browser(FakePage(has_trigger=False))

    result = await trigger_submit.submit_proposal_modal(
        source_name="ponisha",
        page_url=PROJECT_URL,
        base_url="https://ponisha.ir",
        cookies={"pss-at": "fixture"},
        project_id="765797",
        amount=9_000_000,
        days=14,
        description=DESCRIPTION,
        dry_run=True,
        form_spec=FORM_SPEC.as_dict(),
    )

    assert result.status is SubmissionStatus.FAILED
    assert result.payload_debug["reason_code"] == "proposal_trigger_not_found"
    assert result.payload_debug["page"]["forms"] == 0


def test_the_static_page_has_no_form_so_the_click_is_the_only_way_in():
    form, _payload = find_bid_form(MODAL_PAGE, BID)

    assert form is None


# ----------------------------------------------------------- 2) the title
def test_the_breadcrumb_title_is_cut_to_exactly_the_project_name():
    assert clean_project_title(BREADCRUMB_TITLE) == TITLE


def test_enrichment_uses_the_cut_title_and_the_real_description():
    project = PROFILE.enrich_detail(MODAL_PAGE, _project(), DETAIL)

    assert project.title == TITLE
    assert "خواندن قیمت محصولات" in project.description
    assert "ثبت شده در دسته بندی" not in project.title


# ------------------------------------------------------- 3) the description block
def test_a_description_never_comes_from_the_related_projects_block():
    settings = copy.deepcopy(DETAIL)
    # Even with no end marker, the related block must not leak in.
    settings["description_fallback"] = {
        "start_markers": ["زمان باقی‌مانده برای ارسال پیشنهاد"],
        "end_markers": [],
    }

    project = PROFILE.enrich_detail(RELATED_PAGE, _project(external_id="765471"), settings)

    assert "خواندن قیمت محصولات" in project.description
    assert "ربات فروشگاهی" not in project.description


# --------------------------------------------------- 4) contact details in the text
def test_a_generated_text_with_a_link_email_and_phone_is_cleaned():
    text = (
        "سلام و وقت بخیر. من علی هستم. نمونه‌کار: https://example.com/work "
        "ایمیل علی@example.com و شماره 09000000000 و آیدی @ali_test."
    )

    cleaned = strip_contact_details(text)

    for banned in ("https://", "example.com", "09000000000", "@ali_test", "علی@example.com"):
        assert banned not in cleaned
    assert "سلام و وقت بخیر" in cleaned


def test_a_text_that_still_has_a_contact_is_refused_by_the_gate():
    settings = ProposalSettings()
    plan = ProposalPlan(
        amount=9_000_000,
        days=14,
        description="سلام. برای هماهنگی به تلگرام من پیام بده. قیمت ۹,۰۰۰,۰۰۰ تومان است.",
    )

    errors = validate_plan(
        plan, settings, _project(), extra_issues=PROFILE.proposal_text_issues(plan.description)
    )

    assert any("اطلاعات تماس" in error for error in errors)


class _ContactClient:
    """Both answers still carry a contact detail; the repair pass cannot fix it."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.calls = 0

    async def complete(self, _system, _user, *, max_tokens=None):
        self.calls += 1
        return SimpleNamespace(text=self.text, model="fixture", latency_ms=1, usage={}, truncated=False)


class _NoSanitizeGenerator(ProposalGenerator):
    """Keep the contact detail, so the generator must refuse it, not send it."""

    def _clean_output(self, text: str, rules=None) -> str:
        return enforce_identity(sanitize_llm_text(text), self.profile)


def _long_text(extra: str) -> str:
    body = (
        "این پروژه را می‌توانم با یک سرویس پایدار و تست خودکار انجام دهم. "
        "خواندن قیمت‌ها با محدودیت نرخ انجام می‌شود و هر خطا در لاگ ثبت می‌شود. "
        "تحویل مرحله‌ای است و در پایان مستندات کوتاه هم می‌دهم. "
    )
    return f"سلام و وقت بخیر. {body * 3}{extra} قیمت ۹,۰۰۰,۰۰۰ تومان و زمان تحویل ۱۴ روز است."


@pytest.mark.asyncio
async def test_a_text_that_keeps_a_contact_after_one_repair_is_skipped():
    project = _project()
    project.raw = {"proposal_rules": PROFILE.proposal_rules()}
    generator = _NoSanitizeGenerator(
        AppConfig(), llm=_ContactClient(_long_text(" برای هماهنگی در تلگرام پیام بده."))
    )

    with pytest.raises(ProposalError) as excinfo:
        await generator.generate(project, 9_000_000, 14)

    assert "ممنوع" in str(excinfo.value)


# ------------------------------------------------- 5) the too-short answer
class _ShortClient:
    def __init__(self) -> None:
        self.systems: list[str] = []

    async def complete(self, system, _user, *, max_tokens=None):
        self.systems.append(system)
        return SimpleNamespace(
            text="سلام، آماده‌ام.", model="fixture", latency_ms=1, usage={}, truncated=False
        )


@pytest.mark.asyncio
async def test_a_too_short_answer_is_retried_once_and_then_skipped():
    client = _ShortClient()
    generator = ProposalGenerator(AppConfig(), llm=client)

    with pytest.raises(ProposalError) as excinfo:
        await generator.generate(_project(), 9_000_000, 14)

    assert len(client.systems) == 2  # exactly one retry, no loop
    assert "فقط متن پیشنهاد" in client.systems[1]  # the retry prompt is firm and short
    assert "کوتاه" in str(excinfo.value)
