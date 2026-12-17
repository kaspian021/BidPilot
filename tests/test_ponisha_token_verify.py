"""Ponisha API authentication is distinct from its server-rendered web session.

With the encrypted cookie alone `GET /dashboard` answers 307 to /users/login, so
the API check establishes only that the API token works. The user-facing listing
must separately prove web authentication before the bot claims a signed-in session.
"""

from __future__ import annotations

import base64
import dataclasses
import json

import httpx
import pytest
import respx

from bidpilot.config import AppConfig, Profile, RuntimeConfig, Secrets
from bidpilot.models import Project
from bidpilot.sources.ponisha.adapter import PonishaSource

USER_ID = 4277243
FUTURE = 4102444800
PAST = 1_700_000_000
ME = "https://api.ponisha.ir/api/v1/users/me"
DASHBOARD = "https://ponisha.ir/dashboard"


def _b64(value: dict) -> str:
    raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def make_token(exp: int = FUTURE) -> str:
    return (
        f"{_b64({'alg': 'HS256'})}."
        f"{_b64({'sub': str(USER_ID), 'exp': exp, 'jti': 'fixture'})}."
        "fixture-signature"
    )


def _source(token: str | None, expires_at: int | None = FUTURE, **settings) -> PonishaSource:
    source = PonishaSource(
        settings={"discovery": {"mode": "selectors"}, **settings},
        config=AppConfig(
            profile=Profile(first_name="علی", full_name="علی"),
            runtime=RuntimeConfig(submit_mode="dry_run", request_timeout_seconds=5),
        ),
        secrets=Secrets(_env_file=None),
    )
    source.credentials = dataclasses.replace(
        source.credentials,
        cookie="pss-at=fixture-cookie",
        method="cookie",
        token=token,
        token_expires_at=expires_at,
    )
    return source


@respx.mock
async def test_the_api_accepting_the_token_does_not_claim_a_web_session():
    me = respx.get(ME).mock(
        return_value=httpx.Response(
            200, json={"data": {"user_id": USER_ID, "username": "fixture-user", "type": "فریلنسر"}}
        )
    )
    source = _source(make_token())
    source._invalidate_expired_session = lambda: None
    source.check_listing = lambda: _guest_listing()

    ok, detail = await source.verify_session()

    assert ok is False
    assert me.called
    assert "/market" in detail
    assert source.last_verify_report.get("reason_code") == "web_session_guest"
    assert source.last_verify_report.get("api_session_ok") is True
    assert source.last_verify_report.get("user_id") == USER_ID
    assert source._session_proven is False
    await source.aclose()


@respx.mock
async def test_web_session_evidence_is_required_even_when_the_api_accepts_the_token():
    respx.get(ME).mock(
        return_value=httpx.Response(200, json={"data": {"user_id": USER_ID}})
    )
    source = _source(make_token())
    source.check_listing = lambda: _logged_in_listing()

    ok, detail = await source.verify_session()

    assert ok is True
    assert "نشست وب" in detail
    assert source.last_verify_report.get("reason_code") == "web_session_logged_in"
    assert source.last_verify_report.get("api_session_ok") is True
    assert source._session_proven is True
    await source.aclose()


async def _guest_listing():
    from bidpilot.sources.html_market import ListingCheck

    return ListingCheck(
        True,
        "16 projects",
        16,
        reason_code="listing_ok",
        web_session_state="logged_out",
        web_session_evidence="guest_header_pair",
    )


async def _logged_in_listing():
    from bidpilot.sources.html_market import ListingCheck

    return ListingCheck(
        True,
        "16 projects",
        16,
        reason_code="listing_ok",
        web_session_state="logged_in",
        web_session_evidence="control:خروج",
    )


@respx.mock
async def test_a_token_the_api_rejects_is_not_a_working_session():
    respx.get(ME).mock(return_value=httpx.Response(401))
    dashboard = respx.get(DASHBOARD).mock(return_value=httpx.Response(200, text="shell"))
    source = _source(make_token())

    ok, detail = await source.verify_session()

    assert ok is False
    assert not dashboard.called
    assert "/market" in detail
    assert source.last_verify_report.get("reason_code") == "token_rejected_by_api"
    await source.aclose()


@respx.mock
async def test_an_expired_token_is_refused_before_any_request():
    me = respx.get(ME).mock(return_value=httpx.Response(200, json={"data": {"user_id": USER_ID}}))
    source = _source(make_token(exp=PAST), expires_at=PAST)

    ok, detail = await source.verify_session()

    assert ok is False
    assert "منقضی" in detail
    assert not me.called
    assert source.last_verify_report.get("reason_code") == "token_expired"
    await source.aclose()


def test_the_sites_me_endpoint_is_configured():
    source = _source(make_token())
    assert source.api_url(source.api_settings().get("me_path", "")) == ME


@respx.mock
async def test_bearer_token_is_sent_to_the_api_but_not_to_marketplace_html():
    api = respx.get(ME).mock(return_value=httpx.Response(200, json={"data": {"user_id": USER_ID}}))
    listing_url = "https://ponisha.ir/search/projects?filterSkillsByUserId=4277243"
    listing = respx.get(listing_url).mock(
        return_value=httpx.Response(200, text="<html><body>projects</body></html>")
    )
    source = _source(make_token())

    await source.api_get_json("/users/me")
    await source.get_html(listing_url)

    assert api.calls[0].request.headers["authorization"] == f"Bearer {make_token()}"
    assert "authorization" not in listing.calls[0].request.headers
    await source.aclose()


def _project() -> Project:
    return Project(source="ponisha", external_id="765671", title="تست")


def test_the_run_and_day_limits_refuse_further_proposals(monkeypatch):
    source = _source(
        make_token(),
        proposal={"limits": {"max_per_run": 1, "max_per_day": 5}},
    )
    assert source._proposal_quota_refusal() == ""

    source._sent_this_run = 1
    assert "این اجرا" in source._proposal_quota_refusal()

    source._sent_this_run = 0
    monkeypatch.setattr(source, "_sent_today", lambda: 5)
    assert "امروز" in source._proposal_quota_refusal()


def test_the_site_default_run_limit_is_enforced():
    """Ponisha's own config sets the run limit; it is not silently unlimited."""
    source = _source(make_token())
    max_per_run = source.proposal_settings().max_per_run

    assert max_per_run == 3
    source._sent_this_run = max_per_run
    assert "این اجرا" in source._proposal_quota_refusal()


@pytest.mark.asyncio
async def test_a_plan_refusal_never_reaches_the_browser(monkeypatch):
    source = _source(make_token(), proposal={"validation": {"min_description_chars": 40}})
    monkeypatch.setattr(source, "_verified_login_gate", lambda: (True, ""))

    called = {"builtin": False}

    async def builtin(*_args, **_kwargs):
        called["builtin"] = True
        raise AssertionError("no browser flow for a refused plan")

    monkeypatch.setattr(source, "_submit_bid_builtin", builtin)
    from bidpilot.models import Proposal, SubmissionStatus

    result = await source.submit_bid(_project(), Proposal(text="سلام"), 5_000_000, 14)

    assert result.status is SubmissionStatus.SKIPPED
    assert "پیشنهاد فرستاده نشد" in result.message
    assert called["builtin"] is False
    await source.aclose()
