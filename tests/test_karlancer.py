"""Karlancer: the measured facts, behind the shared interface.

Every test here uses a saved fixture or a fake client — no network and no bid.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from bidpilot.config import AppConfig, FiltersConfig, Secrets
from bidpilot.filters import ProjectFilter
from bidpilot.models import Project, Proposal, SubmissionStatus
from bidpilot.sources.karlancer.adapter import KarlancerSource, load_default_settings
from bidpilot.sources.karlancer.api import apply_project_data, own_bid_codes
from bidpilot.sources.karlancer.listing import projects_from_links
from bidpilot.sources.karlancer.profile import KarlancerProfile, profile_for
from bidpilot.sources.karlancer.slug import is_project_code, project_code

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
REAL_SLUG = "قالب-فروشگاهی-باکالا-376r3r9nm894"
REAL_URL = f"https://www.karlancer.com/projects/{REAL_SLUG}"

NO_TOKENS_HTML = """
<html><body>
  <h1>طراحی قالب فروشگاهی</h1>
  <p>برای ثبت پیشنهاد روی این پروژه، توکن لازم است.</p>
  <button>خرید پیشنهاد برنزی</button>
  <button>خرید پیشنهاد نقره‌ای</button>
  <button>خرید پیشنهاد طلایی</button>
</body></html>
"""

OPEN_HTML = """
<html><body>
  <h1>طراحی قالب فروشگاهی</h1>
  <a href="/projects/x-123456">ثبت پیشنهاد روی پروژه</a>
</body></html>
"""


def source(settings: dict | None = None) -> KarlancerSource:
    return KarlancerSource(
        settings=dict(load_default_settings(), **(settings or {})),
        config=AppConfig(),
        secrets=Secrets(_env_file=None),
    )


# ------------------------------------------------------------------- slug/code
def test_project_code_is_the_last_dash_segment_of_a_real_slug():
    assert project_code(REAL_SLUG) == "376r3r9nm894"
    assert project_code(REAL_URL) == "376r3r9nm894"
    assert project_code("https://www.karlancer.com/projects/telegram-bot-9x2k1m4q7b") == "9x2k1m4q7b"
    assert is_project_code("376r3r9nm894")
    assert not is_project_code("قالب")


# ----------------------------------------------------------------------- auth
@pytest.mark.asyncio
async def test_verify_session_is_logged_out_when_the_local_storage_token_is_absent():
    src = source()
    assert src.credentials.token in (None, "")
    ok, message = await src.verify_session()
    assert ok is False
    assert src.last_verify_report["reason_code"] == "logged_out"
    assert src.last_verify_report["local_storage_key"] == "auth-token"
    assert "auth-token" in message


def test_auth_header_uses_the_site_profile_local_storage_key_and_prefix():
    from dataclasses import replace

    from bidpilot.jwt_token import decode_jwt  # the token is not a real JWT

    src = source()
    src.credentials = replace(src.credentials, token="a.b.c", token_expires_at=None)
    assert decode_jwt("a.b.c") is None
    assert src.site_profile.auth.mode == "bearer_local_storage"
    assert src.site_profile.auth.local_storage_key == "auth-token"
    # an unreadable token is still sent as the header the site expects
    assert src.headers()["Authorization"] == "Bearer a.b.c"


# --------------------------------------------------------------------- detail
@pytest.mark.asyncio
async def test_project_detail_is_read_from_the_public_json_fixture(monkeypatch):
    payload = json.loads((FIXTURES / "karlancer_project.json").read_text(encoding="utf-8"))
    src = source()
    project = Project(
        source="karlancer",
        external_id="376r3r9nm894",
        title="placeholder",
        url=REAL_URL,
    )

    async def fake_json(path):
        assert path.startswith("publics/projects/376r3r9nm894")
        return payload

    async def fake_html(path):
        return OPEN_HTML

    monkeypatch.setattr(src, "public_json", fake_json)
    monkeypatch.setattr(src, "get_html", fake_html)

    enriched = await src.enrich_project(project)

    assert enriched.title == "طراحی قالب فروشگاهی با کالا"
    assert "ووکامرس" in enriched.description
    assert enriched.budget is not None and enriched.budget.max == 25_000_000
    assert "وردپرس (WordPress)" in enriched.skills
    assert enriched.raw["site_id"] == "347996"
    assert enriched.raw["proposal_availability"] == "open"


# ------------------------------------------------------------------ search list
def test_the_saved_search_page_yields_one_project_per_unique_slug():
    html = (FIXTURES / "karlancer_search.html").read_text(encoding="utf-8")
    projects = projects_from_links(html, "https://www.karlancer.com", "karlancer")

    assert [p.external_id for p in projects] == ["376r3r9nm894", "9x2k1m4q7b"]
    assert projects[0].title == "طراحی قالب فروشگاهی با کالا"
    assert projects[0].url == REAL_URL
    # a navigation link is never a project
    assert all(p.title not in {"همه پروژه‌ها", "طراحی سایت"} for p in projects)


def test_theme_list_rows_use_the_card_parser_and_fall_back_to_links():
    profile = KarlancerProfile()
    html = (FIXTURES / "karlancer_search.html").read_text(encoding="utf-8")
    parsed = profile.apply_list_rows(html, [], "karlancer", "https://www.karlancer.com")
    assert len(parsed) == 2

    existing = [Project(source="karlancer", external_id="keep", title="kept")]
    assert profile.apply_list_rows(html, existing, "karlancer", "https://www.karlancer.com") is existing


# -------------------------------------------------------------------- no tokens
def test_buy_token_buttons_mean_no_tokens_and_the_project_is_skipped_quietly(caplog):
    profile = KarlancerProfile()
    state = profile.proposal_state(NO_TOKENS_HTML)
    assert state["available"] is False
    assert state["state"] == "no_tokens"
    assert state["evidence"] == "خرید پیشنهاد برنزی"

    project = Project(
        source="karlancer",
        external_id="376r3r9nm894",
        title="طراحی قالب فروشگاهی با کالا",
        url=REAL_URL,
        raw={
            "proposal_availability": state["state"],
            "proposal_availability_reason": state["reason"],
        },
    )
    flt = ProjectFilter(FiltersConfig(require_budget=False, require_skill_match=False))
    with caplog.at_level(logging.INFO, logger="bidpilot.filters"):
        decision = flt.evaluate(project)

    assert decision.allowed is False
    assert "توکن" in decision.reason
    assert "reason=no_tokens" in caplog.text


def test_a_page_with_the_trigger_is_open_and_an_empty_page_is_unknown():
    profile = KarlancerProfile()
    assert profile.proposal_state(OPEN_HTML)["state"] == "open"
    unknown = profile.proposal_state("<html><body>هیچ چیز</body></html>")
    assert unknown["state"] == "unknown" and unknown["available"] is None


# ---------------------------------------------------------------------- submit
@pytest.mark.asyncio
async def test_the_single_submit_call_is_never_invoked_without_the_explicit_flag():
    src = source()
    calls: list[str] = []

    async def fake_post(project, proposal, amount, days):
        calls.append(str(project.external_id))
        return src.fail("called")

    src._post_proposal = fake_post  # type: ignore[method-assign]
    project = Project(source="karlancer", external_id="376r3r9nm894", title="t", url=REAL_URL)
    result = await src.submit_bid(project, Proposal(text="متن", generated_by="test"), 1_000_000, 10)

    assert result.status is SubmissionStatus.SKIPPED
    assert result.payload_debug["reason_code"] == "submit_not_confirmed"
    assert calls == []

    src.settings["bid"]["live_submit"] = True
    await src.submit_bid(project, Proposal(text="متن", generated_by="test"), 1_000_000, 10)
    assert calls == ["376r3r9nm894"]


# --------------------------------------------------------------- config / api
def test_every_karlancer_value_is_reachable_from_config_yaml():
    settings = load_default_settings()
    assert settings["base_url"] == "https://www.karlancer.com"
    assert settings["list"]["path"] == "/search"
    assert settings["detail"]["path"] == "{url}"
    assert settings["auth"]["mode"] == "bearer_local_storage"
    assert settings["auth"]["local_storage_key"] == "auth-token"
    assert settings["auth"]["user_storage_key"] == "user.data"
    assert settings["api"]["base_url"].endswith("/api")
    assert settings["api"]["my_bids_path"] == "/bids/?page=1"
    assert settings["bid"]["live_submit"] is False
    assert settings["bid"]["costs_credits"] is True
    assert "ارسال پیشنهاد" in settings["bid"]["proposal_form"]["submit_labels"]

    profile = profile_for(settings)
    assert profile.auth.local_storage_key == "auth-token"
    assert "ارسال پیشنهاد" in profile.form.submit_labels


def test_apply_project_data_keeps_one_project_scoped():
    payload = json.loads((FIXTURES / "karlancer_project.json").read_text(encoding="utf-8"))
    project = Project(source="karlancer", external_id="376r3r9nm894", title="x")
    merged, data = apply_project_data(project, payload, "https://www.karlancer.com", "karlancer")
    assert data["id"] == 347996
    assert merged.budget.min == 15_000_000 and merged.budget.max == 25_000_000
    assert merged.url == REAL_URL


def test_own_bids_list_gives_project_codes():
    payload = {"data": [{"project": {"code": "376r3r9nm894"}}, {"project_code": "9x2k1m4q7b"}]}
    assert own_bid_codes(payload) == {"376r3r9nm894", "9x2k1m4q7b"}


# --------------------------------------------- guest HTTP page proves nothing
async def test_buy_buttons_on_the_plain_http_page_do_not_skip_the_project(caplog):
    """Karlancer's login lives in localStorage: the HTTP page is always the guest view,
    and guests are always offered the buy buttons. That must not skip every project."""
    src = source()

    async def guest_page(self, *args, **kwargs):
        return NO_TOKENS_HTML

    src.get_html = guest_page.__get__(src)
    project = Project(source="karlancer", external_id="376r3r9nm894", title="t", url=REAL_URL)
    with caplog.at_level(logging.INFO):
        state = await src._page_availability(project)
    assert state["state"] == "unknown" and state["available"] is None
    assert "trusted=False" in caplog.text

    # the switch exists for the day the page is proven to know the account
    trusting = source({"detail": {**load_default_settings()["detail"], "trust_http_page_no_tokens": True}})
    trusting.get_html = guest_page.__get__(trusting)
    assert (await trusting._page_availability(project))["state"] == "no_tokens"
