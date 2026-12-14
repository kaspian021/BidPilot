"""ParsKoders: the measured markup, behind the shared interface.

Fixtures are built from the real page shapes (list with ``#bid-send`` links,
the offcanvas form, the bid card, the signed-in/out header). No network.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from typer.testing import CliRunner

from bidpilot import form_check
from bidpilot.cli import app
from bidpilot.config import AppConfig, FiltersConfig, Secrets
from bidpilot.filters import ProjectFilter
from bidpilot.models import Project, Proposal, SubmissionStatus
from bidpilot.sources.parscoders import detail, listing, proposal_form
from bidpilot.sources.parscoders.adapter import ParscodersSource, load_default_settings
from bidpilot.sources.parscoders.profile import profile_for
from bidpilot.sources.parscoders.session import session_state

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
SETTINGS = load_default_settings()
LIST_HTML = (FIXTURES / "parscoders_list.html").read_text(encoding="utf-8")
PROJECT_HTML = (FIXTURES / "parscoders_project.html").read_text(encoding="utf-8")
CARD_HTML = (FIXTURES / "parscoders_bid_card.html").read_text(encoding="utf-8")
RSS_XML = (FIXTURES / "parscoders_rss.xml").read_text(encoding="utf-8")
BASE = "https://parscoders.com"


# ------------------------------------------------------------------- session
def test_the_signed_in_header_proves_the_login():
    state = session_state(PROJECT_HTML, SETTINGS["auth"])
    assert state["state"] == "logged_in"
    assert state["evidence"] == "control:داشبورد"


def test_a_signed_out_page_shows_only_the_login_control():
    html = (FIXTURES / "parscoders_logged_out.html").read_text(encoding="utf-8")
    state = session_state(html, SETTINGS["auth"])
    assert state["state"] == "logged_out"
    assert state["evidence"] == "control:ورود"


def test_an_account_link_alone_is_enough_evidence():
    html = '<html><body><header><a href="/coder/conversations">گفت‌وگوها</a></header></body></html>'
    assert session_state(html, {})["evidence"].startswith("account_link:/coder/")


# ---------------------------------------------------------------------- list
def test_list_links_lose_the_bid_send_suffix_and_keep_the_numeric_id():
    projects = listing.parse_projects(LIST_HTML, SETTINGS["list"], "parscoders", BASE)

    assert [p.external_id for p in projects] == ["621237", "621245"]
    assert projects[0].url == f"{BASE}/project/621237"
    assert "#bid-send" not in projects[0].url
    assert projects[1].url == f"{BASE}/project/621245"
    assert projects[0].budget is not None and projects[0].budget.is_known


def test_project_id_works_for_both_detail_url_forms():
    assert listing.project_id(f"{BASE}/project/621237") == "621237"
    assert listing.project_id(f"{BASE}/project/621237#bid-send") == "621237"
    assert listing.project_id(f"{BASE}/project/621237/some-slug") == "621237"
    assert listing.project_id(f"{BASE}/about") == ""


def test_the_rss_feed_is_a_list_source_when_enabled():
    projects = listing.parse_rss(RSS_XML, "parscoders", BASE)

    assert [p.external_id for p in projects] == ["621237", "621245"]
    assert projects[0].title == "ساخت ربات تلگرام فروشگاهی"
    assert projects[0].url == f"{BASE}/project/621237"
    assert projects[0].budget is not None
    assert (projects[0].budget.min, projects[0].budget.max) == (500_000, 1_500_000)


def test_rss_is_configured_but_off_by_default():
    assert SETTINGS["list"]["rss_url"] == "/project/rss"
    assert SETTINGS["list"]["use_rss"] is False
    assert listing.rss_is_enabled(SETTINGS["list"]) is False


def test_paged_list_uses_the_site_own_path():
    assert listing.list_path(SETTINGS["list"]) == "/project/list"
    assert listing.page_path(SETTINGS["list"], 1) == "/project/list"
    assert listing.page_path(SETTINGS["list"], 3) == "/project/only-available/3"


# -------------------------------------------------------------------- detail
def test_detail_title_is_the_page_title_without_the_brand():
    assert detail.page_title(PROJECT_HTML) == "ساخت ربات تلگرام فروشگاهی"
    assert detail.clean_title("پروژه ساخت ربات تلگرام | پارس‌کدرز") == "ساخت ربات تلگرام"
    assert profile_for(SETTINGS).detail_title(PROJECT_HTML) == "ساخت ربات تلگرام فروشگاهی"


# ---------------------------------------------------------------------- form
def test_form_controls_are_the_measured_ones():
    profile = profile_for(SETTINGS)
    spec = profile.form

    assert spec.amount_names == ("bidAmount",)
    assert spec.days_names == ("deadline",)
    assert spec.description_names == ("message",)
    assert spec.payment_prefixes == ("initEscrowPercent", "expertGuaranteePercent")
    assert "ارسال پیشنهاد/ توضیح" in spec.submit_labels
    assert ".js-bid-send-parent" in spec.dialog_selectors
    assert proposal_form.FORM_ID == "init_message_form"
    assert proposal_form.SUBMIT_ID == "msg_submit_btn"


def test_the_form_and_its_buttons_are_found_in_the_page():
    form = proposal_form.find_form(PROJECT_HTML)
    assert form is not None
    assert form.get("name") == "init_message"
    assert proposal_form.submit_label(PROJECT_HTML) == "ارسال پیشنهاد/ توضیح"
    assert proposal_form.trigger_label(PROJECT_HTML) == "ارسال پیشنهاد"
    names = {node.get("name") for node in form.select("input, textarea") if node.get("name")}
    assert {"_token", "bidAmount", "deadline", "message", "validDays"} <= names


def test_a_rendered_bid_card_means_already_bid_and_is_skipped_quietly(caplog):
    state = proposal_form.proposal_availability(CARD_HTML)
    assert state["available"] is False
    assert state["state"] == "already_bid"
    assert state["card"]["amount"] == "1,000,000"
    assert "7 روز" in state["card"]["validity"]

    project = Project(
        source="parscoders",
        external_id="621237",
        title="ساخت ربات تلگرام فروشگاهی",
        url=f"{BASE}/project/621237",
        raw={
            "proposal_availability": state["state"],
            "proposal_availability_reason": state["reason"],
        },
    )
    flt = ProjectFilter(FiltersConfig(require_budget=False, require_skill_match=False))
    with caplog.at_level(logging.INFO, logger="bidpilot.filters"):
        decision = flt.evaluate(project)

    assert decision.allowed is False
    assert "قبلاً" in decision.reason
    assert "reason=already_bid" in caplog.text


def test_a_page_with_the_form_is_open():
    state = proposal_form.proposal_availability(PROJECT_HTML)
    assert state["available"] is True and state["state"] == "open"


# -------------------------------------------------------------------- submit
def _source(settings: dict | None = None) -> ParscodersSource:
    merged = dict(SETTINGS)
    merged.update(settings or {})
    return ParscodersSource(settings=merged, config=AppConfig(), secrets=Secrets(_env_file=None))


@pytest.mark.asyncio
async def test_submit_is_not_called_while_live_submit_is_false():
    src = _source()
    calls: list[str] = []

    async def fake_post(project, proposal, amount, days):
        calls.append(str(project.external_id))
        return src.fail("called")

    src._post_proposal = fake_post  # type: ignore[method-assign]
    project = Project(source="parscoders", external_id="621237", title="t")
    result = await src.submit_bid(project, Proposal(text="متن", generated_by="test"), 1_000_000, 14)

    assert result.status is SubmissionStatus.SKIPPED
    assert result.payload_debug["reason_code"] == "submit_not_confirmed"
    assert calls == []

    src.settings["bid"]["live_submit"] = True  # stale runtime override is not trusted
    again = await src.submit_bid(project, Proposal(text="متن", generated_by="test"), 1_000_000, 14)
    assert again.status is SubmissionStatus.SKIPPED
    assert calls == []


# ----------------------------------------------------------------- check-form
def test_check_form_accepts_the_parscoders_site(monkeypatch):
    seen: dict[str, str] = {}

    async def fake_snapshot(url, profile, **kwargs):
        seen["url"] = url
        seen["profile"] = profile.name
        return {
            "url": url,
            "trigger_found": True,
            "trigger_clicked": True,
            "dialog_opened": True,
            "dialog": "div",
            "fields": [
                {"tag": "input", "name": "bidAmount", "placeholder": "", "type": "text"},
                {"tag": "input", "name": "deadline", "placeholder": "", "type": "text"},
                {"tag": "textarea", "name": "message", "placeholder": "توضیحات", "type": ""},
            ],
            "submit_label": "ارسال پیشنهاد/ توضیح",
        }

    monkeypatch.setattr(form_check, "collect_snapshot", fake_snapshot)
    url = f"{BASE}/project/621237"
    result = CliRunner().invoke(app, ["check-form", "--site", "parscoders", "--project", url])

    assert result.exit_code == 0, result.output
    assert seen == {"url": url, "profile": "parscoders"}
    out = result.output
    assert f"page: {url}" in out
    assert "dialog: opened" in out
    assert "field: bidAmount" in out and "field: message" in out
    assert "submit: ارسال پیشنهاد/ توضیح" in out
