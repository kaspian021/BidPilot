"""The default build must never submit a bid or application, even on stale config."""

from __future__ import annotations

import asyncio

from bidpilot.config import AppConfig, Secrets
from bidpilot.models import SubmissionStatus
from bidpilot.site_registry import SiteAnalysis
from bidpilot.sources.html_market import HtmlMarketSource
from bidpilot.sources.jobs_api import JobBoard


def _analysis() -> SiteAnalysis:
    return SiteAnalysis(
        is_freelance_marketplace=True,
        site_name="نمونه بازار",
        confidence=0.99,
        evidence=["صفحه فهرست پروژه‌های آزاد"],
        listing_path="/projects",
        card_selector="article.project-card",
        title_selector="h2 a",
        project_link_selector="a.project-link",
        detail_path_template="/projects/{external_id}",
        bid_form_selector="form#bid",
        amount_selector="input[name=amount]",
        proposal_selector="textarea[name=proposal]",
        bid_ready=True,
    )


def test_site_registry_metadata_cannot_enable_submit():
    cfg = _analysis().market_config("https://market.example", bid_enabled=True)
    assert cfg["bid"]["enabled"] is False
    assert cfg["bid"]["live_submit"] is not True
    assert cfg["bid"]["browser_submit"] is False
    assert cfg["bid"]["form_selectors"] == []
    assert cfg["bid"]["success_text_contains"] == []


def test_html_market_constructor_relocks_trusted_and_user_overrides():
    class CustomMarket(HtmlMarketSource):
        name = "custom-market"
        _bidpilot_custom_marketplace = True
        default_settings = {
            "base_url": "https://market.example",
            "bid": {
                "enabled": True,
                "live_submit": True,
                "browser_submit": True,
                "form_selectors": ["form#bid"],
                "fields": {"amount": ["input[name=amount]"]},
                "success_text_contains": ["پیشنهاد ثبت شد"],
            },
        }

    source = CustomMarket(
        {
            "bid": {
                "enabled": True,
                "live_submit": True,
                "browser_submit": True,
                "form_selectors": ["form.other"],
            }
        },
        AppConfig(),
        Secrets(),
    )
    assert source.settings["bid"]["enabled"] is False
    assert source.settings["bid"]["live_submit"] is False
    assert source.settings["bid"]["browser_submit"] is False
    result = asyncio.run(source.submit_bid(None, None, 100, 2))
    assert result.status == SubmissionStatus.SKIPPED
    assert result.payload_debug["request_sent"] is False


def test_job_board_never_calls_site_apply_with_stale_true_flag():
    class CountingBoard(JobBoard):
        name = "counting-board"

        def __init__(self):
            super().__init__({"base_url": "https://jobs.example", "job": {"live_apply": True}})
            self.apply_called = False

        async def _apply(self, job):
            self.apply_called = True
            return super()._apply(job)

    board = CountingBoard()
    result = asyncio.run(board.apply(None))
    assert board.settings["job"]["live_apply"] is False
    assert board.live_apply() is False
    assert result.ok is False
    assert result.reason == "live_apply_disabled"
    assert board.apply_called is False
