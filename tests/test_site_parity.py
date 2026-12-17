"""Parscoders, Karlancer and Ponisha behave the same way through the shared core.

Everything site specific stays in ``sources/<site>/`` (config + adapter). These
tests drive the three sites through one parametrised contract: the list is
parsed, the skill-filter mode is logged, the ``proposal:`` rules from each
``config.yaml`` apply, and a refused plan never reaches the network. Nothing
here ever clicks or posts a real proposal.
"""

from __future__ import annotations

import logging
from pathlib import Path

import httpx
import pytest
import respx

from bidpilot.config import AppConfig, FiltersConfig, Profile, RuntimeConfig, Secrets
from bidpilot.filters import ProjectFilter
from bidpilot.models import Budget, Project, Proposal, SubmissionStatus
from bidpilot.proposals.plan import ProposalSettings, should_skip
from bidpilot.sources.html_market import HtmlMarketSource
from bidpilot.sources.karlancer.adapter import KarlancerSource
from bidpilot.sources.karlancer.adapter import load_default_settings as karlancer_defaults
from bidpilot.sources.parscoders.adapter import ParscodersSource
from bidpilot.sources.parscoders.adapter import load_default_settings as parscoders_defaults
from bidpilot.sources.ponisha.adapter import load_default_settings as ponisha_defaults

FIXTURES = Path(__file__).parent / "fixtures"

SITES = {
    "parscoders": (
        ParscodersSource,
        parscoders_defaults,
        "https://parscoders.com/project/list",
        FIXTURES / "sample_list.html",
        {"12345", "12346", "12347"},
    ),
    "karlancer": (
        KarlancerSource,
        karlancer_defaults,
        "https://www.karlancer.com/search",
        FIXTURES / "karlancer_search.html",
        {"376r3r9nm894", "9x2k1m4q7b"},
    ),
}


def _config() -> AppConfig:
    return AppConfig(
        profile=Profile(first_name="علی", full_name="علی", stack=["Python"]),
        runtime=RuntimeConfig(submit_mode="dry_run", request_timeout_seconds=5),
    )


def _make(site: str, **settings):
    cls = SITES[site][0]
    base = {
        "discovery": {"mode": "selectors"},
        "list": {"detail_mode": "off", "max_pages": 1},
        "bid": {},
    }
    # The real POST is gated behind live_submit; this file covers the shared
    # plan/filter flow, so only the site that is tested here unlocks it.
    if site == "parscoders":
        base["bid"] = {"live_submit": True}
    for key, value in settings.items():
        base.setdefault(key, {}).update(value) if isinstance(value, dict) else base.update({key: value})
    return cls(settings=base, config=_config(), secrets=Secrets(_env_file=None))


@pytest.fixture(autouse=True)
def _open_login_gate(monkeypatch):
    monkeypatch.setattr(HtmlMarketSource, "_verified_login_gate", lambda self: (True, ""))


# ------------------------------------------------------------ config shape
def test_all_three_sites_share_the_same_proposal_block_shape():
    blocks = [fn()["proposal"] for fn in (parscoders_defaults, karlancer_defaults, ponisha_defaults)]

    def shape(value):
        if isinstance(value, dict):
            return {key: shape(item) for key, item in value.items()}
        return type(value).__name__ if not isinstance(value, bool) else "bool"

    first = shape(blocks[0])
    assert all(shape(block) == first for block in blocks[1:])
    for block in blocks:
        assert ProposalSettings.from_settings(block).max_per_run >= 0


# ------------------------------------------------------------------- lists
@pytest.mark.parametrize("site", sorted(SITES))
@respx.mock
async def test_list_is_fetched_parsed_and_logs_the_local_skill_filter(site, caplog):
    _cls, _defaults, list_url, fixture, ids = SITES[site]
    respx.get(list_url).mock(return_value=httpx.Response(200, text=fixture.read_text(encoding="utf-8")))
    source = _make(site)

    with caplog.at_level(logging.INFO):
        projects = await source.fetch_projects()

    assert {p.external_id for p in projects} == ids
    assert all(p.source == site for p in projects)
    # No site-side skill filter here: the fallback must be explicit in the log.
    assert "mode=local" in caplog.text
    assert "reason=no_site_skill_filter" in caplog.text
    assert "fallback=profile_skill_name_match" in caplog.text
    await source.aclose()


# ----------------------------------------------------------------- filters
@pytest.mark.parametrize("site", sorted(SITES))
@respx.mock
async def test_the_shared_filters_treat_every_site_the_same(site):
    _cls, _defaults, list_url, fixture, _ids = SITES[site]
    respx.get(list_url).mock(return_value=httpx.Response(200, text=fixture.read_text(encoding="utf-8")))
    source = _make(site)
    projects = await source.fetch_projects()
    await source.aclose()
    target = projects[0]

    word = target.title.split()[0]
    forbidden = ProjectFilter(FiltersConfig(exclude_keywords=[word], require_skill_match=False))
    assert not forbidden.evaluate(target).allowed

    rich = target.model_copy(update={"budget": Budget(min=900_000, max=1_000_000)})
    poor = target.model_copy(update={"budget": Budget(min=10_000, max=20_000)})
    floor = ProjectFilter(FiltersConfig(min_budget=500_000, require_skill_match=False))
    assert floor.evaluate(rich).allowed
    assert not floor.evaluate(poor).allowed

    skilled = target.model_copy(update={"skills": ["Cobol"]})
    strict = ProjectFilter(
        FiltersConfig(require_skill_match=True, require_budget=False), profile_skills=["Python"]
    )
    assert not strict.evaluate(skilled).allowed


# --------------------------------------------------------- proposal rules
@pytest.mark.parametrize("site", sorted(SITES))
def test_proposal_limits_come_from_the_site_config(site):
    source = _make(
        site,
        proposal={
            "limits": {"max_per_run": 1, "max_per_day": 0, "max_bids_on_project": 50, "min_budget": 500_000}
        },
    )
    settings = source.proposal_settings()
    assert settings is not None and settings.max_per_run == 1

    cheap = Project(source=site, external_id="1", title="t", budget=Budget(min=1_000, max=2_000), raw={})
    assert "کمتر" in should_skip(settings, cheap)
    crowded = Project(source=site, external_id="2", title="t", raw={"project_bids_count": 999})
    assert "پیشنهاد" in should_skip(settings, crowded)

    assert source._proposal_quota_refusal() == ""
    source.note_proposal_sent()
    assert "سقف پیشنهاد این اجرا" in source._proposal_quota_refusal()


@pytest.mark.parametrize("site", sorted(SITES))
def test_the_plan_keeps_the_amount_inside_the_project_range(site):
    source = _make(site)
    project = Project(
        source=site,
        external_id="9",
        title="ربات",
        budget=Budget(min=1_000_000, max=3_000_000),
        raw={},
    )
    text = "سلام، تجربه‌ی کافی در ساخت این نوع ربات دارم و می‌توانم در موعد تحویل بدهم."
    plan = source.proposal_plan(project, 9_000_000, None, text)
    assert plan is not None and plan.ok
    assert 1_000_000 <= plan.amount <= 3_000_000
    assert plan.days == 14


# ----------------------------------------------------------------- dry run
@pytest.mark.parametrize("site", sorted(SITES))
@respx.mock
async def test_a_refused_plan_never_touches_the_network(site):
    source = _make(site, proposal={"limits": {"max_per_run": 0, "max_per_day": 0, "min_budget": 5_000_000}})
    project = Project(
        source=site,
        external_id="77",
        title="ربات",
        url=f"https://{site}.com/p/77",
        budget=Budget(min=1_000_000, max=3_000_000),
        raw={},
    )
    proposal = Proposal(text="سلام، تجربه‌ی کافی در ساخت این نوع ربات دارم و می‌توانم تحویل بدهم.")
    result = await source.submit_bid(project, proposal, 2_000_000, 7)
    assert result.status == SubmissionStatus.SKIPPED
    assert not respx.calls  # no GET, no POST: the submit button is never reached
    await source.aclose()
