"""A second site plugs into the same core with no core change.

``DemoProfile`` is a tiny fake marketplace cooked up in this test. It supplies
its own labels, field names and text rules, and the shared core runs the full
flow with them: list, detail, proposal gate and the browser form. Nothing in
``src/bidpilot`` knows this site exists.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from bidpilot.config import AppConfig, Profile, RuntimeConfig, Secrets
from bidpilot.models import Proposal, SubmissionResult, SubmissionStatus
from bidpilot.sources import html_market
from bidpilot.sources.html_market import HtmlMarketSource
from bidpilot.sources.site_api import ProposalFormSpec, ProposalTextRules, SiteProfile

CODEWORD = "CODEWORD-9"
LIST_HTML = """
<html><body>
  <article class="card">
    <a href="/project/9">Demo project | DemoMarket</a>
    <p class="desc">Build a small widget for the demo market.</p>
  </article>
</body></html>
"""
DETAIL_HTML = """
<html><body>
  <h1>Demo project | DemoMarket</h1>
  <div id="project-description">
    Build a small widget for the demo market. It reads a file and writes a report.
    Related projects
    An older project nobody asked for.
  </div>
</body></html>
"""


class DemoProfile(SiteProfile):
    name = "demo"
    modal_submit = True
    form = ProposalFormSpec(
        trigger_labels=("Open proposal",),
        trigger_deny_labels=("Post a project",),
        trigger_href_terms=("proposal",),
        submit_labels=("Send proposal",),
        cancel_labels=("Cancel",),
        amount_names=("bid_amount",),
        days_names=("delivery_days",),
        description_names=("message",),
        featured_labels=("Featured",),
        login_paths=("/login",),
    )
    text = ProposalTextRules(
        prompt_rules=f"- Never write {CODEWORD} in the text.",
        banned=(("codeword", CODEWORD),),
        strip=(rf"\b{CODEWORD}\b",),
        min_answer_chars=200,
    )

    def clean_title(self, title: str) -> str:
        return title.replace(" | DemoMarket", "").strip()

    def clean_description(self, text: str) -> str:
        return text.split("Related projects")[0].strip()

    def proposal_state(self, html: str, settings=None) -> dict:
        return {
            "available": True,
            "state": "open",
            "reason": "",
            "evidence": "fixture",
            "has_trigger": True,
        }


class DemoSource(HtmlMarketSource):
    name = "demo"
    default_base_url = "https://demo.test"
    site_profile = DemoProfile()


SETTINGS = {
    "base_url": "https://demo.test",
    "discovery": {"mode": "selectors"},
    "list": {
        "path": "/projects",
        "max_pages": 1,
        "min_items_per_page": 1,
        "card_selectors": ["article.card"],
        "detail_mode": "on_demand",
        "fields": {
            "title": ["a[href*='/project/']"],
            "link": ["a[href*='/project/']"],
            "description": [".desc"],
        },
        "id_regex": "/projects?/(\\d+)",
    },
    "detail": {
        "path": "/project/{external_id}",
        "prefer_detail_heading": True,
        "detail_fields": {"description": ["#project-description"]},
        "require_project_scope_for_details": True,
    },
    "proposal": {
        "amount": {"mode": "fixed", "fixed": 900_000, "min": 100_000, "max": 5_000_000},
        "days": {"default": 10},
        "validation": {"min_description_chars": 40},
    },
    "bid": {"modal_submit": True, "playbook": "off"},
    "auth": {},
}


def _source() -> DemoSource:
    config = AppConfig(
        profile=Profile(first_name="علی", full_name="علی اقبالی"),
        runtime=RuntimeConfig(submit_mode="dry_run", request_timeout_seconds=5),
    )
    return DemoSource(settings=dict(SETTINGS), config=config, secrets=Secrets(_env_file=None))


async def _get_html(self, path, **kwargs):
    return LIST_HTML if "project/" not in str(path) else DETAIL_HTML


@pytest.mark.asyncio
async def test_a_new_site_runs_the_list_and_detail_flow_through_the_core(monkeypatch):
    monkeypatch.setattr(HtmlMarketSource, "get_html", _get_html)
    source = _source()

    projects = await source.fetch_projects()

    assert [project.external_id for project in projects] == ["9"]
    project = projects[0]
    # The site's own cleaner removed its suffix; the core applied no site rule.
    assert project.raw["proposal_rules"]["prompt_rules"].startswith("- Never write")
    enriched = await source.enrich_project(project)
    assert enriched.title == "Demo project"
    assert enriched.description.startswith("Build a small widget")
    assert "older project" not in enriched.description
    await source.aclose()


@pytest.mark.asyncio
async def test_the_core_passes_this_site_form_spec_and_refuses_its_banned_text(monkeypatch):
    calls: list[dict] = []

    async def fake_modal(**kwargs):
        calls.append(kwargs)
        return SubmissionResult(status=SubmissionStatus.DRY_RUN, message="dry run")

    monkeypatch.setattr(html_market, "submit_proposal_modal", fake_modal)
    monkeypatch.setattr(HtmlMarketSource, "get_html", _get_html)
    source = _source()
    source.credentials_present = lambda: True
    source._verified_login_gate = lambda: (True, "")

    class _Cookies:
        def set(self, *_args, **_kwargs):
            pass

    class _Client:
        cookies = _Cookies()

        async def get(self, *_args, **_kwargs):
            return SimpleNamespace(
                status_code=200,
                text=DETAIL_HTML,
                url="https://demo.test/project/9",
                headers={"content-type": "text/html"},
            )

    async def _client():
        return _Client()

    source.client = _client
    project = (await source.fetch_projects())[0]

    refused = await source.submit_bid(
        project, Proposal(text=f"سلام، {CODEWORD} در متن.", generated_by="test"), 900_000, 10
    )
    assert refused.status is SubmissionStatus.SKIPPED
    assert any("اطلاعات تماس" in issue for issue in refused.payload_debug.get("errors", []))
    assert calls == []  # a refused plan never opens the form

    clean = "سلام و وقت بخیر. این پروژه را با یک برنامه‌ی روشن انجام می‌دهم و تحویل مرحله‌ای است."
    result = await source.submit_bid(
        project, Proposal(text=clean, generated_by="test"), 900_000, 10
    )

    assert result.status is SubmissionStatus.DRY_RUN
    assert len(calls) == 1
    assert calls[0]["form_spec"]["trigger_labels"] == ["Open proposal"]
    assert calls[0]["form_spec"]["amount_names"] == ["bid_amount"]
    await source.aclose()


@pytest.mark.asyncio
async def test_the_generator_uses_the_site_text_rules_without_importing_the_site(monkeypatch):
    from bidpilot.proposals.generator import ProposalGenerator

    monkeypatch.setattr(HtmlMarketSource, "get_html", _get_html)
    source = _source()
    project = (await source.fetch_projects())[0]
    client = _AnswerClient()
    generator = ProposalGenerator(AppConfig(), llm=client)

    proposal = await generator.generate(project, 900_000, 10)

    assert CODEWORD not in proposal.text
    assert CODEWORD in client.system_prompt  # the site prompt rule reached the model
    assert project.raw["proposal_rules"]["banned"]
    await source.aclose()


class _AnswerClient:
    def __init__(self) -> None:
        self.system_prompt = ""

    async def complete(self, system, _user, *, max_tokens=None):
        self.system_prompt = system
        return SimpleNamespace(
            text=f"سلام و وقت بخیر. {CODEWORD} را می‌نویسم. "
            + "این پروژه را با یک برنامه‌ی روشن انجام می‌دهم. " * 6
            + "قیمت ۹۰۰,۰۰۰ تومان و زمان تحویل ۱۰ روز است.\nبا احترام، علی اقبالی",
            model="fixture",
            latency_ms=1,
            usage={},
            truncated=False,
        )


# ------------------------------------------------------------ core purity
CORE_MODULES = (
    "src/bidpilot/sources/html_market.py",
    "src/bidpilot/sources/html_parser.py",
    "src/bidpilot/sources/trigger_submit.py",
    "src/bidpilot/sources/site_api.py",
    "src/bidpilot/sources/registry.py",
    "src/bidpilot/proposals/generator.py",
    "src/bidpilot/proposals/plan.py",
    "src/bidpilot/proposals/prompts.py",
)
#: Ponisha identity and its measured selectors — never in a shared module.
#: Persian UI sentences (errors, button names shown to the user) are app text,
#: not site identity, so they stay where the user reads them.
PONISHA_STRINGS = (
    "ponisha",
    "filterSkillsByUserId",
    "api.ponisha.ir",
    "form#proposal-form",
    "form#bid-form",
    "__NEXT_DATA__",
)


def test_no_core_module_imports_or_names_the_ponisha_site():
    root = Path(__file__).resolve().parents[1]
    for relative in CORE_MODULES:
        text = (root / relative).read_text(encoding="utf-8")
        for banned in PONISHA_STRINGS:
            assert banned not in text, f"{relative} still contains {banned!r}"
        for line in text.splitlines():
            stripped = line.strip().lower()
            if stripped.startswith(("import ", "from ")):
                assert "ponisha" not in stripped, f"{relative} imports a site package: {line!r}"
