"""The Ponisha proposal flow, the awarded-project skip and the learner guards.

Real run (run=r7ef7a2) problems covered here:

* the proposal form is not a static ``<form>``: a «ارسال پیشنهاد» button opens a
  modal, and the button lives outside the project detail container;
* the learner clicked ``button[name=create-project]`` and left the project page,
  then a truncated ``MuiButton-contai`` selector matched nothing;
* an awarded project still cost a full proposal generation;
* a truncated LLM answer silently became a template proposal.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from bidpilot.config import FiltersConfig
from bidpilot.filters import ProjectFilter
from bidpilot.models import Project, Proposal, SubmissionResult, SubmissionStatus
from bidpilot.proposals.generator import ProposalError, ProposalGenerator
from bidpilot.proposals.llm_client import LLMError
from bidpilot.sitepath import learner
from bidpilot.sitepath.schema import PlaybookError, check_selector, truncated_selector
from bidpilot.sources import html_market
from bidpilot.sources.html_parser import find_bid_form
from bidpilot.sources.ponisha.profile import PROFILE
from bidpilot.sources.ponisha.proposal_page import (
    find_proposal_triggers,
    proposal_availability,
    proposal_trigger_label,
    proposal_trigger_selector,
)

ROOT = Path(__file__).resolve().parents[1]
PONISHA = yaml.safe_load((ROOT / "src/bidpilot/sources/ponisha/config.yaml").read_text(encoding="utf-8"))
DETAIL = PONISHA["detail"]
BID = PONISHA["bid"]
TRIGGER_HTML = (ROOT / "tests/fixtures/ponisha_proposal_trigger.html").read_text(encoding="utf-8")
AWARDED_HTML = (ROOT / "tests/fixtures/ponisha_project_awarded.html").read_text(encoding="utf-8")


def _project(**overrides) -> Project:
    data = {
        "source": "ponisha",
        "external_id": "765964",
        "title": "تبدیل سایت موجود به اپلیکیشن تبدیل صدا و ویدیو به متن",
        "url": "https://ponisha.ir/project/765964/app",
    }
    data.update(overrides)
    return Project(**data)


# --------------------------------------------------------------- trigger page
def test_no_static_form_but_the_trigger_is_found_on_the_whole_page():
    form, _payload = find_bid_form(TRIGGER_HTML, BID)
    triggers = find_proposal_triggers(TRIGGER_HTML)

    assert form is None  # the Next.js page has no <form> at all
    assert len(triggers) == 1
    # The trigger sits in an <aside>, outside the project detail container.
    assert triggers[0].find_parent("aside") is not None
    assert "ارسال پیشنهاد" in proposal_trigger_label(TRIGGER_HTML)


def test_trigger_selector_is_unique_and_never_the_create_project_control():
    selector = proposal_trigger_selector(TRIGGER_HTML)

    assert selector
    assert "create-project" not in selector
    assert "ثبت پروژه" not in proposal_trigger_label(TRIGGER_HTML)


def test_trigger_page_is_open_for_proposals():
    availability = proposal_availability(TRIGGER_HTML, DETAIL)

    assert availability["available"] is True
    assert availability["state"] == "open"


# ------------------------------------------------------------ awarded project
def test_awarded_project_is_not_available_with_a_persian_reason():
    availability = proposal_availability(AWARDED_HTML, DETAIL)

    assert availability["available"] is False
    assert availability["state"] == "awarded"
    assert "انتخاب کرده" in availability["reason"]


def test_awarded_project_is_skipped_by_the_filter_before_any_llm_call():
    project = PROFILE.enrich_detail(AWARDED_HTML, _project(external_id="765945"), DETAIL)
    flt = ProjectFilter(FiltersConfig(require_skill_match=False), profile_skills=["Python"])

    decision = flt.evaluate(project)

    assert project.raw["proposal_availability"] == "awarded"
    assert not decision.allowed
    assert "انتخاب کرده" in decision.reason


def test_missing_trigger_and_countdown_close_the_project():
    html = TRIGGER_HTML.replace("ارسال پیشنهاد", "ارسال").replace(
        "زمان باقی‌مانده برای ارسال پیشنهاد", "پروژه"
    )

    availability = proposal_availability(html, DETAIL)

    assert availability["available"] is False
    assert availability["state"] == "closed"
    assert "پیشنهاد نمی‌پذیرد" in availability["reason"]


# ------------------------------------------------------- modal submit routing
@pytest.mark.asyncio
async def test_page_without_a_form_routes_to_the_modal_flow(monkeypatch):
    calls: list[dict] = []

    async def fake_modal(**kwargs):
        calls.append(kwargs)
        return SubmissionResult(
            status=SubmissionStatus.SUBMITTED,
            message="پیشنهاد از پنجرهٔ بازشو ثبت شد.",
            payload_debug={"engine": "proposal_modal"},
        )

    monkeypatch.setattr(html_market, "submit_proposal_modal", fake_modal)

    class _Response:
        status_code = 200
        text = TRIGGER_HTML.replace(
            "<body>", "<body><header><a href='/users/logout'>خروج</a></header>"
        )
        url = "https://ponisha.ir/project/765964"
        headers = {"content-type": "text/html"}

    class _Cookies:
        def set(self, *_args, **_kwargs):  # pragma: no cover - no JS cookies here
            pass

    class _Client:
        cookies = _Cookies()
        calls = 0

        async def get(self, *_args, **_kwargs):
            _Client.calls += 1
            return _Response()

    source = object.__new__(html_market.HtmlMarketSource)
    source.name = "ponisha"
    source.settings = {"base_url": "https://ponisha.ir", "bid": BID, "detail": DETAIL, "auth": {}}
    source.site_profile = PROFILE
    source.config = SimpleNamespace(runtime=SimpleNamespace(user_agent=""))
    source.credentials_present = lambda: True

    async def _client():
        return _Client()

    source.client = _client

    result = await html_market.HtmlMarketSource._submit_bid_builtin(
        source, _project(), Proposal(text="سلام، پیشنهاد من …", generated_by="test"), 12_000_000, 10
    )

    assert result.status is SubmissionStatus.SUBMITTED
    assert len(calls) == 1
    assert calls[0]["amount"] == 12_000_000
    assert calls[0]["days"] == 10
    assert calls[0]["page_url"] == "https://ponisha.ir/project/765964"


@pytest.mark.asyncio
async def test_awarded_page_never_reaches_the_modal_flow(monkeypatch):
    async def boom(**_kwargs):  # pragma: no cover - must not run
        raise AssertionError("the modal must not open for an awarded project")

    monkeypatch.setattr(html_market, "submit_proposal_modal", boom)

    class _Response:
        status_code = 200
        text = AWARDED_HTML
        url = "https://ponisha.ir/project/765945"
        headers = {"content-type": "text/html"}

    class _Cookies:
        def set(self, *_args, **_kwargs):
            pass

    class _Client:
        cookies = _Cookies()

        async def get(self, *_args, **_kwargs):
            return _Response()

    source = object.__new__(html_market.HtmlMarketSource)
    source.name = "ponisha"
    source.settings = {"base_url": "https://ponisha.ir", "bid": BID, "detail": DETAIL, "auth": {}}
    source.site_profile = PROFILE
    source.config = SimpleNamespace(runtime=SimpleNamespace(user_agent=""))
    source.credentials_present = lambda: True

    async def _client():
        return _Client()

    source.client = _client

    result = await html_market.HtmlMarketSource._submit_bid_builtin(
        source, _project(external_id="765945"), Proposal(text="سلام", generated_by="test"), 3_000_000, 7
    )

    assert result.status is SubmissionStatus.SKIPPED
    assert "انتخاب کرده" in result.message


# ------------------------------------------------------------ learner guards
def test_truncated_css_selector_is_rejected():
    assert truncated_selector("button.MuiButtonBase-root.MuiButton-root.MuiButton-contai")
    with pytest.raises((PlaybookError, ValueError)):
        check_selector("button.MuiButton-contai")
    # a complete class name is still accepted
    assert check_selector("button.MuiButton-root.MuiButton-contained")


def test_click_that_leaves_the_project_page_counts_as_leaving():
    assert learner._still_on_project(
        "https://ponisha.ir/project/765964/app?tab=1", "https://ponisha.ir/project/765964/app"
    )
    assert not learner._still_on_project(
        "https://ponisha.ir/new-project", "https://ponisha.ir/project/765964"
    )


def test_create_project_control_is_never_the_proposal_trigger():
    assert learner._forbidden_control("button[name='create-project']")
    assert learner._forbidden_control("ثبت پروژه")
    assert not learner._forbidden_control("ارسال پیشنهاد")


class _FakeLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    async def count(self):
        return 1

    @property
    def first(self):
        return self

    async def wait_for(self, **_kwargs):
        return None

    async def click(self, **_kwargs):
        self.page.clicked.append(self.selector)
        if self.page.navigate_on_click:
            self.page.url = "https://ponisha.ir/new-project"

    async def evaluate(self, _script):
        return "button ارسال پیشنهاد"


class _FakePage:
    def __init__(self, url: str, *, navigate_on_click: bool) -> None:
        self.url = url
        self.navigate_on_click = navigate_on_click
        self.clicked: list[str] = []
        self.goto_calls: list[str] = []

    def locator(self, selector):
        return _FakeLocator(self, selector)

    async def goto(self, url, **_kwargs):
        self.goto_calls.append(url)
        self.url = url
        return None

    async def content(self):
        return "<html></html>"

    async def title(self):
        return "پروژه"

    async def wait_for_load_state(self, *_args, **_kwargs):
        return None

    async def evaluate(self, script, *_args):
        if "const KEY" in script:  # the learner snapshot
            # A field keeps the page out of the "static page without a form"
            # shortcut, so the click rules below are still exercised.
            return [{"t": "textarea", "name": "description"}]
        return []


class _FakeLLM:
    def __init__(self, answers: list[str]) -> None:
        self.answers = list(answers)

    async def complete(self, *_args, **_kwargs):
        return SimpleNamespace(text=self.answers.pop(0), truncated=False)


@pytest.mark.asyncio
async def test_learner_records_a_click_that_leaves_the_project_page():
    page = _FakePage("https://ponisha.ir/project/765964", navigate_on_click=True)
    llm = _FakeLLM(
        [
            '{"action":"click","selector":"a.offer-tab"}',
            '{"action":"blocked","reason":"this is a new project page"}',
        ]
    )
    out = learner.LearnOutcome()

    await learner._explore(
        page,
        out,
        "ponisha",
        "https://ponisha.ir",
        llm,
        "learned",
        2,
        "",
        {},
        page_url="https://ponisha.ir/project/765964",
    )

    assert out.playbook is None
    assert out.bad_selectors == ["a.offer-tab"]
    assert page.goto_calls == ["https://ponisha.ir/project/765964"]
    assert any("left the project page" in line for line in out.log)


@pytest.mark.asyncio
async def test_learner_never_clicks_the_create_project_control():
    page = _FakePage("https://ponisha.ir/project/765964", navigate_on_click=True)
    llm = _FakeLLM(['{"action":"click","selector":"button[name=\'create-project\']"}'])
    out = learner.LearnOutcome()

    await learner._explore(
        page,
        out,
        "ponisha",
        "https://ponisha.ir",
        llm,
        "learned",
        1,
        "",
        {},
        page_url="https://ponisha.ir/project/765964",
    )

    assert page.clicked == []  # rejected before the click
    assert out.bad_selectors == ["button[name='create-project']"]


# --------------------------------------------------------- LLM output budget
def _generator() -> ProposalGenerator:
    from bidpilot.config import AppConfig

    config = AppConfig()
    config.llm.max_tokens = 900
    config.proposal.on_generation_failure = "template"
    return ProposalGenerator(config)


@pytest.mark.asyncio
async def test_proposal_uses_a_large_output_budget():
    generator = _generator()
    budgets: list[int] = []

    class _Client:
        async def complete(self, _system, _user, *, max_tokens=None):
            budgets.append(int(max_tokens))
            return SimpleNamespace(
                text="سلام، پیشنهاد من ۱۲٬۰۰۰٬۰۰۰ تومان در ۱۰ روز است." * 6,
                model="free",
                latency_ms=1,
                usage={},
                truncated=False,
            )

    await generator._complete_proposal(_Client(), "system", "user")

    assert budgets and budgets[0] >= 2_400


@pytest.mark.asyncio
async def test_empty_truncated_llm_answer_does_not_become_a_template(monkeypatch):
    generator = _generator()
    error = LLMError("LLM call failed: finish_reason=length, max_tokens=2400")
    error.output_budget = True  # type: ignore[attr-defined]

    async def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(generator, "_generate_with_llm", fail)
    monkeypatch.setattr(ProposalGenerator, "llm_ready", property(lambda self: True))

    with pytest.raises(ProposalError) as excinfo:
        await generator.generate(_project(), 12_000_000, 10)

    assert "سقف خروجی" in str(excinfo.value)
    assert generator.output_budget_exhausted is True
