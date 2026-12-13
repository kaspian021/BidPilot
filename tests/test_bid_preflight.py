"""A logged-out session must be caught before the LLM text is paid for."""

from __future__ import annotations

import time

from bidpilot.config import AppConfig, Profile, Secrets
from bidpilot.sources.html_market import HtmlMarketSource
from bidpilot.sources.parscoders.adapter import ParscodersSource


def _source() -> ParscodersSource:
    return ParscodersSource(
        settings={},
        config=AppConfig(profile=Profile(first_name="a", full_name="a b")),
        secrets=Secrets(_env_file=None),
    )


async def test_recent_guest_page_blocks_bids_without_probing(monkeypatch):
    source = _source()
    calls = []

    async def probe(self):
        calls.append(1)
        return True, ""

    monkeypatch.setattr(HtmlMarketSource, "verify_session", probe)
    source._auth_failed_at = time.monotonic()
    ok, why = await source.bid_preflight()
    assert not ok and "مهمان" in why and not calls


async def test_a_proven_session_is_cached_and_a_dead_one_is_reported(monkeypatch):
    source = _source()
    answers = [(True, ""), (False, "نشست منقضی")]
    calls = []

    async def probe(self):
        calls.append(1)
        return answers[len(calls) - 1]

    monkeypatch.setattr(HtmlMarketSource, "verify_session", probe)
    assert (await source.bid_preflight())[0] and (await source.bid_preflight())[0]
    assert len(calls) == 1  # second answer came from the cache
    source._preflight_ok_at = 0.0
    ok, why = await source.bid_preflight()
    assert not ok and why == "نشست منقضی"
