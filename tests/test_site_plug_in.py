"""A third site needs a folder and a config entry — no pipeline change."""

from __future__ import annotations

import asyncio

from bidpilot.app import build_application
from bidpilot.config import AppConfig, SourceConfig
from bidpilot.sources.html_market import HtmlMarketSource
from bidpilot.sources.registry import register_source
from bidpilot.sources.site_api import ProposalFormSpec, SiteProfile

LIST_HTML = """
<html><body>
  <article class="card"><a href="/job/42">Fix a small bug</a></article>
</body></html>
"""


class ExtraSiteProfile(SiteProfile):
    name = "extra-market"
    form = ProposalFormSpec(trigger_labels=("Apply now",), submit_labels=("Send",))


@register_source("extra-market")
class ExtraMarketSource(HtmlMarketSource):
    name = "extra-market"
    default_base_url = "https://extra.test"
    site_profile = ExtraSiteProfile()
    default_settings = {
        "base_url": "https://extra.test",
        "discovery": {"mode": "selectors"},
        "list": {
            "path": "/jobs",
            "max_pages": 1,
            "min_items_per_page": 1,
            "card_selectors": ["article.card"],
            "fields": {"title": ["a"], "link": ["a"]},
            "id_regex": "/job/(\\d+)",
        },
        "auth": {"mode": "none"},
    }


def _config(enabled: bool) -> AppConfig:
    return AppConfig(
        sources=[
            SourceConfig(
                type="extra-market",
                enabled=enabled,
                settings={"base_url": "https://extra.test"},
            )
        ]
    )


def test_a_new_folder_plus_config_section_is_a_working_site():
    application = build_application(_config(True))
    try:
        assert "extra-market" in application.sources
        source = application.sources["extra-market"]
        assert source.name == "extra-market"
        assert source.site_profile.form.submit_labels == ("Send",)
    finally:
        asyncio.run(application.close())


def test_the_same_site_can_be_disabled_in_config():
    application = build_application(_config(False))
    try:
        assert "extra-market" not in application.sources
    finally:
        asyncio.run(application.close())
