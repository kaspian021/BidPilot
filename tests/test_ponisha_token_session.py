"""The account id comes from the Bearer token, and an expired token is a hard stop.

No token and no configured search URL must produce a clear Persian error instead
of an empty run. The token alone must be enough for the list URL to be built,
without any network call.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import time

import pytest

from bidpilot.config import AppConfig, Profile, RuntimeConfig, Secrets
from bidpilot.credentials import site_credentials
from bidpilot.sources.html_market import ListSourceConfigError
from bidpilot.sources.ponisha.adapter import PonishaSource

USER_ID = 4277243
FUTURE = 4102444800
PAST = 1_700_000_000


def _b64(value: dict) -> str:
    raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def make_token(sub: str = str(USER_ID), exp: int = FUTURE) -> str:
    header = _b64({"alg": "HS256", "typ": "JWT"})
    payload = _b64({"sub": sub, "iat": 1_700_000_000, "exp": exp, "jti": "fixture"})
    return f"{header}.{payload}.fixture-signature"


def _config() -> AppConfig:
    return AppConfig(
        profile=Profile(first_name="علی", full_name="علی"),
        runtime=RuntimeConfig(submit_mode="dry_run", request_timeout_seconds=5),
    )


def _source(token: str | None, *, expires_at: int | None = FUTURE, **settings) -> PonishaSource:
    source = PonishaSource(
        settings={"discovery": {"mode": "selectors"}, **settings},
        config=_config(),
        secrets=Secrets(_env_file=None),
    )
    source.credentials = dataclasses.replace(
        source.credentials,
        cookie="pss-at=fixture-cookie" if token else None,
        method="cookie",
        token=token,
        token_expires_at=expires_at,
    )
    return source


@pytest.mark.asyncio
async def test_the_token_sub_builds_the_search_url_without_any_request():
    source = _source(make_token())

    target = await source._search_target()

    assert target.user_id == USER_ID
    assert target.user_id_source == "session"
    assert f"filterSkillsByUserId={USER_ID}" in target.url
    assert target.url.startswith("https://ponisha.ir/search/projects")
    await source.aclose()


@pytest.mark.asyncio
async def test_an_expired_token_is_a_clear_persian_error():
    source = _source(make_token(exp=PAST), expires_at=PAST)

    assert source.bearer_token() == ""
    assert "Authorization" not in source.headers()
    with pytest.raises(ListSourceConfigError) as caught:
        await source._search_target()

    message = str(caught.value)
    assert "منقضی" in message and "/market" in message
    await source.aclose()


@pytest.mark.asyncio
async def test_no_token_and_no_configured_url_is_a_clear_error():
    source = _source(None, list={"search_url": ""})

    with pytest.raises(ListSourceConfigError) as caught:
        await source._search_target()

    message = str(caught.value)
    assert "شناسه" in message and "market" in message
    await source.aclose()


@pytest.mark.asyncio
async def test_a_valid_token_is_sent_as_a_bearer_header():
    source = _source(make_token())

    assert source.headers()["Authorization"] == f"Bearer {source.credentials.token}"
    assert "Authorization" not in source.credentials.headers
    await source.aclose()


@pytest.mark.asyncio
async def test_a_configured_url_with_an_id_never_needs_the_token():
    url = f"https://ponisha.ir/search/projects?filterSkillsByUserId={USER_ID}"
    source = _source(None, list={"search_url": url})

    target = await source._search_target()

    assert target.user_id == USER_ID
    assert target.user_id_source == "config"
    await source.aclose()


def test_the_stored_token_is_read_back_with_its_expiry(tmp_path, monkeypatch):
    from bidpilot.settings_store import SettingsStore

    store = SettingsStore(str(tmp_path / "settings.json"))
    token = make_token()
    store.update(
        {
            "credentials.ponisha.token": token,
            "credentials.ponisha.token_expires_at": FUTURE,
        }
    )

    creds = site_credentials("ponisha", store, chat_id=None)

    assert creds.token == token
    assert creds.token_expires_at == FUTURE
    assert creds.has_token is True


def test_token_expiry_in_the_future_is_not_expired():
    from bidpilot.jwt_token import token_is_expired

    assert token_is_expired(int(time.time()) + 3600) is False
    assert token_is_expired(int(time.time()) - 3600) is True
