"""Ponisha reads its project list from a search page already filtered by profile skills.

The bot used to scrape the site-wide listing (305 open projects on the day of the
change) and then throw most of it away in the skill filter. ``list.search_url``
now points at ``/search/projects?filterSkillsByUserId=...``, which the site
itself filters by the profile's skills (14 projects, no login needed).
"""

from __future__ import annotations

import logging
from pathlib import Path

import httpx
import pytest
import respx
import yaml

from bidpilot.config import AppConfig, FiltersConfig, Profile, RuntimeConfig, Secrets
from bidpilot.filters import ProjectFilter
from bidpilot.sources.base import SourceError
from bidpilot.sources.html_market import list_request_target
from bidpilot.sources.ponisha.adapter import PonishaSource
from bidpilot.sources.ponisha.profile import PROFILE

ROOT = Path(__file__).resolve().parents[1]
PONISHA = yaml.safe_load(
    (ROOT / "src/bidpilot/sources/ponisha/config.yaml").read_text(encoding="utf-8")
)
LIST = PONISHA["list"]
DETAIL = PONISHA["detail"]
SEARCH_URL = "https://ponisha.ir/search/projects?filterSkillsByUserId=4277243"
PAGE1 = (ROOT / "tests/fixtures/ponisha_search_page1.html").read_text(encoding="utf-8")
PAGE2 = (ROOT / "tests/fixtures/ponisha_search_page2.html").read_text(encoding="utf-8")
AWARDED = (ROOT / "tests/fixtures/ponisha_project_awarded.html").read_text(encoding="utf-8")
EMPTY_PAGE = "<!doctype html><html><body><main></main></body></html>"


def _config() -> AppConfig:
    return AppConfig(
        profile=Profile(first_name="علی", full_name="علی"),
        runtime=RuntimeConfig(submit_mode="dry_run", request_timeout_seconds=5),
    )


def _source(**settings) -> PonishaSource:
    return PonishaSource(
        settings={"discovery": {"mode": "selectors"}, **settings},
        config=_config(),
        secrets=Secrets(_env_file=None),
    )


# ------------------------------------------------------------------- config
def test_a_configured_search_url_is_used_exactly_as_written():
    assert LIST["path"]  # kept as the fallback when search_url and template are empty

    target, absolute = list_request_target({"search_url": SEARCH_URL}, "https://ponisha.ir")

    assert target == SEARCH_URL
    assert absolute == SEARCH_URL


def test_a_source_without_a_search_url_keeps_its_old_listing_path():
    target, absolute = list_request_target({"path": "/project"}, "https://parscoders.com")

    assert target == "/project"
    assert absolute == "https://parscoders.com/project"


# ------------------------------------------------------------------ parsing
@respx.mock
async def test_projects_are_parsed_from_the_search_page():
    route = respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=PAGE1))
    source = _source(list={"search_url": SEARCH_URL, "max_pages": 1})

    projects = await source.fetch_projects()

    assert route.called
    assert [p.external_id for p in projects] == ["765971", "765926"]
    first = projects[0]
    assert first.source == "ponisha"
    assert first.title == "پیاده‌سازی شبیه‌سازی خط تولید فولاد در FlexSim"
    assert first.url == "https://ponisha.ir/project/765971/flexsim-steel-line"
    assert first.skills[:2] == ["پایتون (Python)", "داده کاوی"]
    assert isinstance(first.raw, dict)
    await source.aclose()


@respx.mock
async def test_the_page_parameter_still_pages_this_search():
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=PAGE1))
    second = respx.get(f"{SEARCH_URL}&page=2").mock(return_value=httpx.Response(200, text=PAGE2))
    source = _source(list={"search_url": SEARCH_URL, "max_pages": 2})

    projects = await source.fetch_projects()

    assert second.called
    assert [p.external_id for p in projects] == ["765971", "765926", "765945"]
    await source.aclose()


@respx.mock
async def test_an_empty_second_page_ends_the_run_without_an_error():
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=PAGE1))
    respx.get(f"{SEARCH_URL}&page=2").mock(return_value=httpx.Response(200, text=EMPTY_PAGE))
    source = _source(list={"search_url": SEARCH_URL, "max_pages": 2})

    projects = await source.fetch_projects()

    assert [p.external_id for p in projects] == ["765971", "765926"]
    await source.aclose()


# ------------------------------------------------------------ keep the guards
def test_an_awarded_project_from_the_search_page_is_still_skipped():
    from bidpilot.sources import html_parser as parser

    projects = parser.parse_list_page(PAGE2, LIST, "ponisha", "https://ponisha.ir")
    project = PROFILE.enrich_detail(AWARDED, projects[0], DETAIL)

    assert project.raw["proposal_availability"] == "awarded"
    decision = ProjectFilter(
        FiltersConfig(require_skill_match=False), profile_skills=["سئو (SEO)"]
    ).evaluate(project)
    assert not decision.allowed
    assert "انتخاب" in decision.reason  # the same Persian skip reason as before


# -------------------------------------------------------------- bad URL guard
@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "ponisha.ir/search/projects",
        "ftp://ponisha.ir/search/projects",
        "https://ponisha.ir",
        "https://",
    ],
)
def test_a_bad_or_missing_search_url_fails_with_a_clear_persian_message(bad):
    with pytest.raises(SourceError) as caught:
        list_request_target({"search_url": bad}, "https://ponisha.ir")

    message = str(caught.value)
    assert "معتبر نیست" in message
    assert "list.search_url" in message


@respx.mock
async def test_a_bad_search_url_stops_the_run_instead_of_returning_an_empty_list():
    source = _source(list={"search_url": "ponisha.ir/search/projects?filterSkillsByUserId=4277243"})

    with pytest.raises(SourceError) as caught:
        await source.fetch_projects()

    assert "معتبر نیست" in str(caught.value)
    await source.aclose()


# ---------------------------------------------------------------- log evidence
@respx.mock
async def test_each_run_logs_the_search_url_and_the_project_count(caplog):
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=PAGE1))
    source = _source(list={"search_url": SEARCH_URL, "max_pages": 1})

    with caplog.at_level(logging.INFO, logger="bidpilot.sources.html_market"):
        projects = await source.fetch_projects()

    messages = [record.getMessage() for record in caplog.records]
    assert any("[MARKET][SEARCH]" in m and SEARCH_URL in m for m in messages)
    assert any("[MARKET][SEARCH-RESULT]" in m and "projects=2" in m for m in messages)
    assert len(projects) == 2
    await source.aclose()
