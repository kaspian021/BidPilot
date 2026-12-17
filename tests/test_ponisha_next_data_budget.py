"""Ponisha budget from the embedded ``__NEXT_DATA__`` JSON (Next.js project page).

The project page has no amount in its visible HTML, so the parser used to return
``not_found`` and the filter skipped every project as "no budget". The budget is
only in ``props.pageProps.dehydratedState.queries[*].state.data`` as
``amount_min``/``amount_max``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from bidpilot.config import FiltersConfig
from bidpilot.filters import ProjectFilter
from bidpilot.models import Project
from bidpilot.sources.html_market import HtmlMarketSource
from bidpilot.sources.ponisha.next_data import next_data_budget
from bidpilot.sources.ponisha.profile import PROFILE

ROOT = Path(__file__).resolve().parents[1]
PONISHA = yaml.safe_load((ROOT / "src/bidpilot/sources/ponisha/config.yaml").read_text(encoding="utf-8"))
DETAIL = PONISHA["detail"]
HTML = (ROOT / "tests/fixtures/ponisha_next_data.html").read_text(encoding="utf-8")
TITLE = "تبدیل سایت موجود به اپلیکیشن تبدیل صدا و ویدیو به متن"


def _project(**overrides) -> Project:
    data = {
        "source": "ponisha",
        "external_id": "765964",
        "title": TITLE,
        "url": "https://ponisha.ir/project/765964/app",
    }
    data.update(overrides)
    return Project(**data)


def test_next_data_budget_is_read_from_the_real_project_record():
    budget = next_data_budget(HTML, "765964")

    assert budget is not None
    assert (budget.min, budget.max) == (10_000_000, 60_000_000)
    assert "amount_min" in budget.source_text


def test_query_order_does_not_matter_and_other_projects_are_ignored():
    # The fixture keeps the project query at index 1 and a recommendation list
    # with its own amounts behind it; only this project's numbers may be used.
    (first_query,) = [
        q for q in json.loads(_next_data_json())["props"]["pageProps"]["dehydratedState"]["queries"]
    ][1:2]
    assert first_query["queryKey"] == ["project-detail", "765964"]

    other_project = next_data_budget(HTML, "111111")
    assert other_project is None  # an unknown id must not borrow a neighbour's budget


def test_detail_page_without_visible_money_gets_the_next_data_budget():
    enriched = PROFILE.enrich_detail(HTML, _project(), DETAIL)

    assert enriched.budget is not None
    assert (enriched.budget.min, enriched.budget.max) == (10_000_000, 60_000_000)
    assert enriched.raw["detail_budget_source"] == "next_data"


def test_next_data_budget_survives_a_detail_page_without_project_scope():
    no_heading = re.sub(r"<header>.*?</header>", "", HTML, flags=re.S)

    enriched = PROFILE.enrich_detail(no_heading, _project(), DETAIL)

    assert enriched.raw["detail_scope_found"] is False
    assert enriched.budget is not None
    assert (enriched.budget.min, enriched.budget.max) == (10_000_000, 60_000_000)


def test_known_budget_is_no_longer_skipped_as_missing():
    project = PROFILE.enrich_detail(HTML, _project(), DETAIL)
    flt = ProjectFilter(FiltersConfig(require_skill_match=False), profile_skills=["Python"])

    decision = flt.evaluate(project)

    assert decision.allowed, decision.reason


def test_page_without_next_data_still_skips_for_a_missing_budget():
    html_without_json = re.sub(r"<script id=\"__NEXT_DATA__\".*?</script>", "", HTML, flags=re.S)
    project = PROFILE.enrich_detail(html_without_json, _project(), DETAIL)
    flt = ProjectFilter(FiltersConfig(require_skill_match=False), profile_skills=["Python"])

    decision = flt.evaluate(project)

    assert project.budget is None
    assert not decision.allowed
    assert "بودجه" in decision.reason


def _next_data_json() -> str:
    match = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', HTML, re.S)
    assert match is not None
    return match.group(1)


@pytest.mark.asyncio
async def test_market_source_keeps_the_next_data_budget_when_scope_is_missing():
    no_heading = re.sub(r"<header>.*?</header>", "", HTML, flags=re.S)
    source = object.__new__(HtmlMarketSource)
    source.settings = {"list": {"detail_mode": "on_demand"}, "detail": DETAIL}
    source._prune_detail_cache = lambda: None

    async def detail_without_scope(project, settings):
        return PROFILE.enrich_detail(no_heading, project, settings)

    source._enrich_one = detail_without_scope

    enriched = await HtmlMarketSource.enrich_project(source, _project())

    assert enriched.description == ""
    assert enriched.budget is not None
    assert (enriched.budget.min, enriched.budget.max) == (10_000_000, 60_000_000)
