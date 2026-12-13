"""The Ponisha search URL must not depend on one hard-coded account id.

The id can come from the config (``list.search_url`` written by hand) or from
the saved session (``users/me`` or a logged-in page's ``__NEXT_DATA__``). A run
with an id in the config must never need a session.
"""

from __future__ import annotations

import dataclasses
import logging
from pathlib import Path

import httpx
import pytest
import respx
import yaml

from bidpilot.config import AppConfig, Profile, RuntimeConfig, Secrets
from bidpilot.sources.base import SourceError
from bidpilot.sources.html_market import ListSourceConfigError
from bidpilot.sources.html_parser import user_id_from_json
from bidpilot.sources.ponisha.adapter import PonishaSource
from bidpilot.sources.ponisha.next_data import user_id_from_html

ROOT = Path(__file__).resolve().parents[1]
PONISHA = yaml.safe_load(
    (ROOT / "src/bidpilot/sources/ponisha/config.yaml").read_text(encoding="utf-8")
)
LIST = PONISHA["list"]
USER_ID = 4277243
SEARCH_URL = f"https://ponisha.ir/search/projects?filterSkillsByUserId={USER_ID}"
API_ME = "https://api.ponisha.ir/api/v1/users/me"
PAGE1 = (ROOT / "tests/fixtures/ponisha_search_page1.html").read_text(encoding="utf-8")
PAGE2 = (ROOT / "tests/fixtures/ponisha_search_page2.html").read_text(encoding="utf-8")
DASHBOARD = (ROOT / "tests/fixtures/ponisha_logged_in_dashboard.html").read_text(encoding="utf-8")
SESSION_VALUE = "test-session-value-never-logged"


def _config() -> AppConfig:
    return AppConfig(
        profile=Profile(first_name="علی", full_name="علی"),
        runtime=RuntimeConfig(submit_mode="dry_run", request_timeout_seconds=5),
    )


def _source(session: bool = False, **settings) -> PonishaSource:
    source = PonishaSource(
        settings={"discovery": {"mode": "selectors"}, **settings},
        config=_config(),
        secrets=Secrets(_env_file=None),
    )
    # Never rely on the machine's real saved session: pin it for every test.
    source.credentials = dataclasses.replace(
        source.credentials,
        cookie=f"PHPSESSID={SESSION_VALUE}" if session else None,
        method="cookie" if session else "none",
    )
    return source


# ------------------------------------------------------------------ parsing
def test_config_ships_no_hard_coded_account_id():
    assert LIST["search_url"] == ""
    assert "{user_id}" in LIST["search_url_template"]
    assert "filterSkillsByUserId" in LIST["search_url_template"]


def test_the_account_id_is_read_from_a_json_reply():
    assert user_id_from_json({"data": {"id": USER_ID, "username": "ali"}}) == USER_ID
    assert user_id_from_json({"user_id": USER_ID}) == USER_ID
    assert user_id_from_json({"data": {"username": "ali"}}) is None
    assert user_id_from_json({"data": {"id": 0}}) is None


def test_the_account_id_is_read_from_the_logged_in_page_and_not_from_a_project():
    assert user_id_from_html(DASHBOARD) == USER_ID
    # The project query in the same page carries a project id; it must not win.
    assert user_id_from_html(PAGE1) is None


# ----------------------------------------------------------- id from config
@respx.mock
async def test_a_configured_url_uses_its_id_and_needs_no_session(caplog):
    search = respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=PAGE1))
    me = respx.get(API_ME).mock(return_value=httpx.Response(200, json={"data": {"id": 1}}))
    dashboard = respx.get("https://ponisha.ir/dashboard").mock(
        return_value=httpx.Response(200, text=DASHBOARD)
    )
    source = _source(list={"search_url": SEARCH_URL, "max_pages": 1})

    with caplog.at_level(logging.INFO, logger="bidpilot.sources.html_market"):
        projects = await source.fetch_projects()

    assert search.called
    assert not me.called and not dashboard.called  # no session lookup at all
    assert len(projects) == 2
    line = next(r.getMessage() for r in caplog.records if "[MARKET][SEARCH]" in r.getMessage())
    assert f"user_id={USER_ID}" in line
    assert "user_id_source=config" in line
    await source.aclose()


# ---------------------------------------------------------- id from session
@respx.mock
async def test_the_id_comes_from_the_session_api_when_the_config_has_none(caplog):
    me = respx.get(API_ME).mock(
        return_value=httpx.Response(200, json={"data": {"id": USER_ID, "username": "ali"}})
    )
    search = respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=PAGE1))
    source = _source(session=True, list={"search_url": "", "max_pages": 1})

    with caplog.at_level(logging.INFO, logger="bidpilot.sources.html_market"):
        projects = await source.fetch_projects()

    assert me.called and search.called
    assert len(projects) == 2
    line = next(r.getMessage() for r in caplog.records if "[MARKET][SEARCH]" in r.getMessage())
    assert f"user_id={USER_ID}" in line
    assert "user_id_source=session" in line
    assert SEARCH_URL in line
    await source.aclose()


@respx.mock
async def test_a_cookie_only_session_never_scrapes_the_dashboard_for_the_id():
    """Ponisha returns 307 to /users/login for the cookie alone: its HTML is not proof.

    The id comes from the Bearer token's `sub`. Without a token the run stops
    with a clear error instead of reading a client-rendered dashboard shell.
    """
    respx.get(API_ME).mock(return_value=httpx.Response(401))
    dashboard = respx.get("https://ponisha.ir/dashboard").mock(
        return_value=httpx.Response(200, text=DASHBOARD)
    )
    search = respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=PAGE1))
    source = _source(session=True, list={"search_url": "", "max_pages": 1})

    with pytest.raises(ListSourceConfigError):
        await source.fetch_projects()

    assert not search.called
    assert not dashboard.called
    await source.aclose()


# -------------------------------------------------------------- no id at all
@respx.mock
async def test_no_id_anywhere_stops_with_a_clear_persian_error():
    respx.get(API_ME).mock(return_value=httpx.Response(401))
    respx.get("https://ponisha.ir/dashboard").mock(return_value=httpx.Response(200, text=PAGE1))
    source = _source(list={"search_url": ""})

    with pytest.raises(ListSourceConfigError) as caught:
        await source.fetch_projects()

    message = str(caught.value)
    assert isinstance(caught.value, SourceError)
    assert "شناسه‌ی کاربری" in message
    assert "list.search_url" in message and "/market" in message
    await source.aclose()


@respx.mock
async def test_a_configured_url_without_an_id_also_needs_the_session():
    source = _source(list={"search_url": "https://ponisha.ir/search/projects"})

    with pytest.raises(ListSourceConfigError) as caught:
        await source.fetch_projects()

    message = str(caught.value)
    assert "filterSkillsByUserId" in message and "list.search_url" in message
    await source.aclose()


@respx.mock
async def test_the_missing_id_error_is_not_swallowed_by_the_selectors_first_retry():
    # The shipped discovery mode is selectors_first; that retry must not turn a
    # configuration problem into an empty run or an AI attempt.
    source = PonishaSource(
        settings={"list": {"search_url": ""}},
        config=_config(),
        secrets=Secrets(_env_file=None),
    )
    source.credentials = dataclasses.replace(source.credentials, cookie=None, method="none")

    with pytest.raises(ListSourceConfigError):
        await source.fetch_projects()

    await source.aclose()


# ------------------------------------------------------------------- paging
@respx.mock
async def test_paging_keeps_the_filter_parameter_when_the_id_came_from_the_session():
    respx.get(API_ME).mock(
        return_value=httpx.Response(200, json={"data": {"id": USER_ID, "username": "ali"}})
    )
    first = respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=PAGE1))
    second = respx.get(f"{SEARCH_URL}&page=2").mock(return_value=httpx.Response(200, text=PAGE2))
    source = _source(session=True, list={"search_url": "", "max_pages": 2})

    projects = await source.fetch_projects()

    assert first.called and second.called
    assert all("filterSkillsByUserId" in str(call.request.url) for call in second.calls)
    assert [p.external_id for p in projects] == ["765971", "765926", "765945"]
    await source.aclose()


# --------------------------------------------------------------------- logs
@respx.mock
async def test_the_search_log_line_contains_no_cookie_or_token(caplog):
    respx.get(API_ME).mock(
        return_value=httpx.Response(200, json={"data": {"id": USER_ID, "username": "ali"}})
    )
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=PAGE1))
    source = _source(session=True, list={"search_url": "", "max_pages": 1})

    with caplog.at_level(logging.DEBUG):
        await source.fetch_projects()

    messages = [record.getMessage() for record in caplog.records]
    assert any("[MARKET][SEARCH]" in m and "user_id_source=session" in m for m in messages)
    for message in messages:
        assert SESSION_VALUE not in message
        assert "PHPSESSID" not in message
        assert "cookie=" not in message.casefold()
    await source.aclose()
