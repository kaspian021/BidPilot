"""The site's own skills-filtered list wins over the local name check.

Ponisha's ``/search/projects?filterSkillsByUserId=<id>`` page already lists the
projects that match the profile's skills. The local check cannot know every
spelling («پایتون (Python)» vs «Python»), so it must never drop a project the
site itself picked. It stays visible as a soft flag in the log.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import httpx
import pytest
import respx

from bidpilot import obs
from bidpilot.config import AppConfig, FiltersConfig, Profile, RuntimeConfig, Secrets
from bidpilot.filters import ProjectFilter
from bidpilot.models import Project
from bidpilot.pipeline import BidPipeline, RunReport
from bidpilot.sources.ponisha.adapter import PonishaSource

ROOT = Path(__file__).resolve().parents[1]
USER_ID = 4277243
SEARCH_URL = f"https://ponisha.ir/search/projects?filterSkillsByUserId={USER_ID}"
PAGE = (ROOT / "tests/fixtures/ponisha_search_page1.html").read_text(encoding="utf-8")


def _config() -> AppConfig:
    return AppConfig(
        profile=Profile(
            first_name="علی",
            full_name="علی",
            stack=["Python", "داده کاوی"],
        ),
        runtime=RuntimeConfig(submit_mode="dry_run", request_timeout_seconds=5),
    )


def _source() -> PonishaSource:
    return PonishaSource(
        settings={
            "discovery": {"mode": "selectors"},
            "list": {
                "search_url": SEARCH_URL,
                "max_pages": 1,
                "skip_own_bids": False,
                "user_id_param": "filterSkillsByUserId",
            },
        },
        config=_config(),
        secrets=Secrets(_env_file=None),
    )


@pytest.fixture(autouse=True)
def _reset_stop_reason():
    obs.set_stop_reason("")
    yield
    obs.set_stop_reason("")


# --------------------------------------------------------------- the list
@respx.mock
async def test_a_site_filtered_list_is_stamped_and_kept(caplog):
    route = respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=PAGE))
    source = _source()

    with caplog.at_level(logging.INFO):
        projects = await source.fetch_projects()

    assert route.called
    assert [project.external_id for project in projects] == ["765971", "765926"]
    for project in projects:
        assert project.raw["list_skill_filter"] == "site"
        assert project.raw["list_skill_filter_user_id"] == USER_ID

    log_text = caplog.text
    assert "[MARKET][SKILL-FILTER]" in log_text
    assert f"user_id={USER_ID}" in log_text
    assert "mode=site" in log_text
    # Every card is kept; the local check is only a flag.
    assert log_text.count("decision=keep") >= 2
    assert "reason=site_list_trusted" in log_text
    # «پایتون (Python)» matches the profile's «Python» after normalisation.
    assert "id=765971" in log_text and "local_match=yes" in log_text

    await source.aclose()


def test_the_local_flag_can_report_a_miss_without_rejecting():
    flt = ProjectFilter(FiltersConfig(require_budget=False), profile_skills=["سئو (SEO)"])
    project = Project(
        source="ponisha",
        external_id="765926",
        title="ربات معرفی دانشگاه‌ها",
        skills=["جنگو (Django)", "پایتون (Python)"],
    )

    matched, profile_skill, project_skill = flt.match_skill(project)

    assert not matched
    assert profile_skill == ""
    assert project_skill in project.skills


async def test_a_site_filtered_project_is_not_skipped_by_the_local_skill_check(caplog):
    flt = ProjectFilter(FiltersConfig(require_budget=False), profile_skills=["Python"])
    project = Project(
        source="ponisha",
        external_id="765971",
        title="پیاده‌سازی شبیه‌سازی خط تولید فولاد در FlexSim",
        skills=["پایتون (Python)", "داده کاوی"],
        raw={"list_skill_filter": "site", "list_skill_filter_user_id": USER_ID},
    )

    pipeline = BidPipeline.__new__(BidPipeline)
    pipeline.live = False
    pipeline.project_filter = flt
    pipeline.pre_enrich_filter = flt
    pipeline.config = AppConfig(
        profile=Profile(first_name="علی", full_name="علی"),
        runtime=RuntimeConfig(notify_digest=True),
    )
    report = RunReport(source="ponisha")

    with caplog.at_level(logging.DEBUG):
        plan = await pipeline._filter_skip_plan(project, report)

    assert plan is None
    assert report.skipped == 0

    # The very same rule without the site-filter stamp is still rejected, so the
    # local rule keeps protecting lists that the site did not filter.
    unfiltered = project.model_copy(update={"raw": {}, "skills": ["جنگو (Django)"]})
    rejected = await pipeline._filter_skip_plan(unfiltered, report)
    assert rejected is not None
    assert "مهارت" in rejected.result.message


# --------------------------------------------------------------- cancelling
async def test_a_cancelled_cycle_logs_a_reason_line(caplog):
    class _Source:
        name = "ponisha"

    class _Pipeline(BidPipeline):
        async def _run_source(self, source):  # noqa: ARG002 - cancelled on purpose
            raise asyncio.CancelledError()

    obs.set_stop_reason("user_stop")
    pipeline = _Pipeline.__new__(_Pipeline)

    with caplog.at_level(logging.WARNING), pytest.raises(asyncio.CancelledError):
        await pipeline.run_source(_Source())

    assert "[PIPELINE][CANCELLED]" in caplog.text
    assert "stage=source_run" in caplog.text
    assert "reason=user_stop" in caplog.text
