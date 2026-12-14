"""Job boards (step 5): parsing, link cleanup, matching, and no apply.

The list and job fixtures are real pages (captured with a browser, then trimmed
of styles/fonts). Jobinja's blocked page is a small sample of its bot check; the
live site did not show it during capture, so no blocked page could be saved.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest
from typer.testing import CliRunner

from bidpilot.cli import app
from bidpilot.config import AppConfig
from bidpilot.job_match import JobMatch, match_job, match_jobs, normalise, skills_for_user
from bidpilot.settings_store import SettingsStore
from bidpilot.sources.jobs_api import (
    JobBoard,
    JobPosting,
    available_job_boards,
    canonical_job_url,
    create_job_board,
    get_job_board_class,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def board(name: str):
    return get_job_board_class(name)()


# ------------------------------------------------------------------- registry
def test_the_three_boards_are_registered_and_separate_from_marketplaces():
    assert available_job_boards() == ["eestekhdam", "jobinja", "jobvision"]
    from bidpilot.sources import available_sources

    assert "jobvision" not in available_sources()  # not a freelance marketplace


# --------------------------------------------------------------- link cleanup
def test_jobvision_links_drop_tracking_parameters_and_keep_the_numeric_id():
    jobs = board("jobvision").parse_list(fixture("jobvision_list.html"))
    first = jobs[0]
    assert first.external_id == "1657844"
    assert first.url.startswith("https://jobvision.ir/jobs/1657844/")
    assert "?" not in first.url
    assert "searchId" not in first.url and "row=" not in first.url
    assert first.title and "|" not in first.title
    assert len(jobs) >= 20


def test_eestekhdam_short_code_and_slug_are_understood():
    jobs = board("eestekhdam").parse_list(fixture("eestekhdam_list.html"))
    first = jobs[0]
    assert first.external_id == "kg66t0"
    assert first.url.startswith("https://www.e-estekhdam.com/kg66t0-")
    assert first.title == "فروشنده و صندوقدار"
    assert first.company == "چرم مریم وطن"
    assert first.city == "تهران"


def test_jobinja_links_drop_ref_and_t_and_use_the_short_code():
    jobs = board("jobinja").parse_list(fixture("jobinja_list.html"))
    first = jobs[0]
    assert first.external_id == "tyzy"
    assert "?_ref" not in first.url and "_t=" not in first.url
    assert first.title == "حسابدار (خانم)"
    assert first.company == "آوان حساب"
    assert first.city.startswith("تهران")
    assert first.posted_at


def test_canonical_url_keeps_real_query_parameters():
    url = canonical_job_url("/jobs/1/x?row=2&searchId=9&keep=yes#top", "https://example.com")
    assert url == "https://example.com/jobs/1/x?keep=yes"


# ------------------------------------------------------------- job pages
def test_jobvision_job_page_uses_the_schema_org_block():
    job = board("jobvision").parse_job(
        fixture("jobvision_job.html"), "https://jobvision.ir/jobs/1585803/example"
    )
    assert job.external_id == "1585803"
    assert job.title == "برنامه نویس Back-End (.Net)"
    assert job.company == "مهدیران"
    assert "تهران" in job.city
    assert job.posted_at.startswith("2026-")
    assert "C#" in job.skills and "SQL Server" in job.skills


def test_eestekhdam_job_page_has_title_company_city_and_requirements():
    job = board("eestekhdam").parse_job(
        fixture("eestekhdam_job.html"),
        "https://www.e-estekhdam.com/kg66t0-example",
    )
    assert job.external_id == "kg66t0"
    assert job.title == "فروشنده و صندوقدار"
    assert job.company == "چرم مریم وطن"
    assert job.city == "تهران"
    assert job.skills and job.description


def test_jobinja_job_page_has_title_company_city_and_skills():
    job = board("jobinja").parse_job(
        fixture("jobinja_job.html"),
        "https://jobinja.ir/companies/avanhesab/jobs/tyzy/example",
    )
    assert job.external_id == "tyzy"
    assert job.title == "حسابدار (خانم)"
    assert job.company == "آوان حساب"
    assert job.city
    assert job.posted_at
    assert job.skills and job.description


# ---------------------------------------------------------------- blocked state
class _FakeResponse:
    def __init__(self, text: str, status_code: int = 200) -> None:
        self.text = text
        self.status_code = status_code


class _FakeClient:
    def __init__(self, text: str, status_code: int = 200) -> None:
        self.response = _FakeResponse(text, status_code)
        self.calls = 0

    async def get(self, url):
        self.calls += 1
        return self.response

    async def aclose(self):
        return None


def test_a_jobinja_bot_check_is_a_blocked_state_not_a_crash(caplog):
    client = _FakeClient(fixture("jobinja_blocked.html"))
    jobinja = get_job_board_class("jobinja")(client=client)
    with caplog.at_level(logging.WARNING):
        jobs = asyncio.run(jobinja.fetch_jobs(5))

    assert jobs == []
    assert client.calls == 1  # no retry, no attempt to defeat the check
    blocked = [r for r in caplog.records if "[JOBS][BLOCKED]" in r.getMessage()]
    assert len(blocked) == 1
    assert "bot_check" in blocked[0].getMessage()


# ------------------------------------------------------------------- matching
def test_persian_and_english_forms_of_the_same_skill_match():
    job = JobPosting(
        site="jobvision",
        external_id="1",
        title="برنامه‌نویس پایتون",
        skills="آشنایی با Django و Docker و SQL",
    )
    match = match_job(job, ["Python", "Django", "Docker", "React"])
    assert match.score > 0
    assert set(match.matched) == {"python", "django", "docker"}
    assert 0 < match.score <= 100


def test_matching_normalises_letters_zwnj_and_digits():
    assert normalise("پایتون") == normalise("پایتون")
    assert normalise("كاري") == normalise("کاری")
    assert normalise("برنامه‌نویس") == "برنامه نویس"
    assert normalise("۱۲۳") == "123"

    job = JobPosting(site="x", external_id="1", title="استخدام برنامه‌نویس", skills="پایتون و ری‌اکت")
    match = match_job(job, ["Python", "React"])
    assert set(match.matched) == {"python", "react"}


def test_a_short_skill_does_not_match_a_longer_word():
    job = JobPosting(site="x", external_id="1", title="JavaScript developer", skills="")
    assert match_job(job, ["Java"]).matched == ()
    assert match_job(job, ["JavaScript"]).matched == ("javascript",)


def test_matches_are_sorted_best_first():
    jobs = [
        JobPosting(site="x", external_id="1", title="حسابدار", skills=""),
        JobPosting(site="x", external_id="2", title="برنامه‌نویس Python", skills="Django, Docker"),
        JobPosting(site="x", external_id="3", title="کارشناس فروش", skills="Python"),
    ]
    matches = match_jobs(jobs, ["Python", "Django"])
    assert [m.job.external_id for m in matches] == ["2", "3", "1"]
    assert all(isinstance(m, JobMatch) for m in matches)


def test_user_skills_come_from_that_user_only(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    store.set("profile.stack", ["Python", "Django"])
    store.set("users.42.profile.skills", ["پایتون", "React"])
    store.set("users.42.profile.stack", ["Dart"])

    assert skills_for_user(store, "42", defaults=["Go"]) == ["پایتون", "React", "Dart"]
    # No user id, no skills: the shared profile is never a person's fallback.
    assert skills_for_user(store, None, defaults=["Go"]) == []
    assert skills_for_user(SettingsStore(tmp_path / "other.json"), "7", defaults=["Go"]) == []


# -------------------------------------------------------------- apply is gated
class _CountingBoard(JobBoard):
    name = "counting"
    config_file = Path("beside-a-board-that-has-no-config.yaml")

    def __init__(self, settings=None):
        super().__init__(settings or {"base_url": "https://example.com", "job": {"live_apply": False}})
        self.calls = 0

    async def _apply(self, job):
        self.calls += 1
        from bidpilot.sources.jobs_api import ApplyResult

        return ApplyResult(True, "sent")


def test_apply_is_never_called_while_live_apply_is_false():
    job = JobPosting(site="count", external_id="1", title="x")
    board = _CountingBoard()

    result = asyncio.run(board.apply(job))

    assert result.ok is False and result.reason == "live_apply_disabled"
    assert board.calls == 0


def test_a_stale_live_apply_override_cannot_submit_an_application():
    job = JobPosting(site="count", external_id="1", title="x")
    board = _CountingBoard({"base_url": "https://example.com", "job": {"live_apply": True}})

    assert board.settings["job"]["live_apply"] is False
    assert board.live_apply() is False
    result = asyncio.run(board.apply(job))

    assert result.ok is False and result.reason == "live_apply_disabled"
    assert board.calls == 0


def test_all_three_boards_keep_live_apply_off():
    for name in available_job_boards():
        item = create_job_board(name)
        assert item.live_apply() is False
        asyncio.run(item.aclose())


# ------------------------------------------------------------------- config
def test_jobs_section_lists_the_boards_independently():
    cfg = AppConfig(jobs=[{"type": "jobvision", "enabled": True}, {"type": "jobinja", "enabled": False}])
    assert cfg.job_source("jobvision").enabled is True
    assert cfg.job_source("jobinja").enabled is False
    assert cfg.source("jobvision") is None


def test_the_shipped_config_has_the_jobs_section():
    from bidpilot.config import load_config

    cfg = load_config(ROOT / "config" / "config.yaml")
    assert [entry.type for entry in cfg.jobs] == ["jobvision", "eestekhdam", "jobinja"]
    assert all(entry.enabled for entry in cfg.jobs)


# ---------------------------------------------------------------------- CLI
def test_jobs_command_prints_one_line_per_job(tmp_path, monkeypatch):
    monkeypatch.setenv("BIDPILOT_SETTINGS_FILE", str(tmp_path / "settings.json"))
    from bidpilot.settings_store import reset_store_cache

    reset_store_cache()
    store = SettingsStore(tmp_path / "settings.json")
    store.set("telegram.chat_ids", ["777"])
    store.set("users.777.profile.skills", ["Python", "Django"])

    class FakeBoard:
        async def fetch_jobs(self, limit):
            return [
                JobPosting(
                    site="jobvision",
                    external_id="1",
                    title="برنامه‌نویس پایتون",
                    company="شرکت الف",
                    city="تهران",
                    url="https://jobvision.ir/jobs/1/x",
                    skills="Django",
                )
            ]

        async def aclose(self):
            return None

    monkeypatch.setattr("bidpilot.sources.jobs_api.create_job_board", lambda *a, **k: FakeBoard())
    result = CliRunner().invoke(app, ["jobs", "--site", "jobvision", "--limit", "5"])

    assert result.exit_code == 0, result.output
    lines = [line for line in result.output.splitlines() if line.count(" | ") >= 4]
    assert len(lines) == 1
    parts = [part.strip() for part in lines[0].split("|")]
    assert parts[0] == "برنامه‌نویس پایتون"
    assert parts[1] == "شرکت الف"
    assert parts[2] == "تهران"
    assert parts[3] == "https://jobvision.ir/jobs/1/x"
    assert parts[4].isdigit()
    assert "python" in parts[5] and "django" in parts[5]


@pytest.mark.parametrize("name", ["jobvision", "eestekhdam", "jobinja"])
def test_each_board_declares_its_login_url(name):
    settings = get_job_board_class(name)().site_config()
    assert str((settings.get("auth") or {}).get("login_url") or "").startswith("http")
