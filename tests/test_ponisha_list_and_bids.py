"""The search page already has the budget and the competition; the API has own bids.

Ponisha's dehydrated search response carries `amount_min`, `amount_max` and
`project_bids_count` per project, so a detail page is not opened for the budget.
`/users/me/bids` (Bearer token) names the projects this account already bid on,
and they must never get a second proposal.
"""

from __future__ import annotations

import base64
import dataclasses
import json
from pathlib import Path

import httpx
import respx

from bidpilot.config import AppConfig, Profile, RuntimeConfig, Secrets
from bidpilot.sources.ponisha.adapter import PonishaSource
from bidpilot.sources.ponisha.next_data import already_bid_project_ids
from bidpilot.sources.ponisha.profile import PROFILE

ROOT = Path(__file__).resolve().parents[1]
USER_ID = 4277243
SEARCH_URL = f"https://ponisha.ir/search/projects?filterSkillsByUserId={USER_ID}"
BIDS_URL = "https://api.ponisha.ir/api/v1/users/me/bids"
PAGE = (ROOT / "tests/fixtures/ponisha_search_rich.html").read_text(encoding="utf-8")
FUTURE = 4102444800


def _b64(value: dict) -> str:
    raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


TOKEN = f"{_b64({'alg': 'HS256'})}.{_b64({'sub': str(USER_ID), 'exp': FUTURE, 'jti': 'fixture'})}.fixture-signature"


def _config() -> AppConfig:
    return AppConfig(
        profile=Profile(first_name="علی", full_name="علی"),
        runtime=RuntimeConfig(submit_mode="dry_run", request_timeout_seconds=5),
    )


def _source(*, token: str = TOKEN, **settings) -> PonishaSource:
    source = PonishaSource(
        settings={"discovery": {"mode": "selectors"}, **settings},
        config=_config(),
        secrets=Secrets(_env_file=None),
    )
    source.credentials = dataclasses.replace(
        source.credentials,
        cookie="pss-at=fixture-cookie",
        method="cookie",
        token=token or None,
        token_expires_at=FUTURE if token else None,
    )
    return source


def _list_settings() -> dict:
    return {
        "search_url": SEARCH_URL,
        "max_pages": 1,
        "skip_own_bids": True,
        "user_id_param": "filterSkillsByUserId",
    }


# ------------------------------------------------------------------- parsing
def test_list_items_carry_budget_and_the_bid_count():
    projects = PROFILE.parse_list(
        PAGE, {"card_selectors": ["article:has(a[href*='/project/'])"]}, "ponisha", "https://ponisha.ir"
    )

    by_id = {project.external_id: project for project in projects}
    first = by_id["765671"]
    assert first.title == "طراحی ربات تلگرام برای فروش بلیت"
    assert first.budget is not None
    assert (first.budget.min, first.budget.max) == (2_000_000, 9_000_000)
    assert first.raw["project_bids_count"] == 12
    assert first.raw["amount_min"] == 2_000_000
    assert first.raw["amount_max"] == 9_000_000
    assert first.skills[:2] == ["پایتون (Python)", "جنگو (Django)"]
    assert first.url == "https://ponisha.ir/project/765671/telegram-bot"
    assert by_id["765700"].budget.max == 15_000_000


def test_a_page_without_cards_still_yields_the_search_rows():
    html = PAGE.replace("<article>", "<section>").replace("</article>", "</section>")

    projects = PROFILE.parse_list(html, {"card_selectors": []}, "ponisha", "https://ponisha.ir")

    assert [project.external_id for project in projects] == ["765671", "765700"]


def test_own_bid_ids_are_read_from_any_reasonable_reply():
    assert already_bid_project_ids({"data": [{"project_id": 765671}, {"project": {"id": 765700}}]}) == {
        "765671",
        "765700",
    }
    assert already_bid_project_ids({"data": {"data": [{"project_id": "765671"}]}}) == {"765671"}
    assert already_bid_project_ids({"data": []}) == set()
    assert already_bid_project_ids(None) == set()


# --------------------------------------------------------------- own bids
@respx.mock
async def test_a_project_already_bid_on_is_skipped():
    search = respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=PAGE))
    seen: dict[str, str] = {}

    def bids(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization", "")
        return httpx.Response(200, json={"data": [{"project_id": 765671, "amount": 70000000}]})

    respx.get(BIDS_URL).mock(side_effect=bids)
    source = _source(
        list=_list_settings(),
        api={"base_url": "https://api.ponisha.ir/api/v1", "my_bids_path": "/users/me/bids"},
    )

    projects = await source.fetch_projects()

    assert search.called and seen["auth"] == f"Bearer {TOKEN}"
    assert [project.external_id for project in projects] == ["765700"]
    await source.aclose()


@respx.mock
async def test_without_a_token_the_list_still_works_and_no_api_call_is_made():
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=PAGE))
    bids = respx.get(BIDS_URL).mock(return_value=httpx.Response(200, json={"data": []}))
    source = _source(
        token="",
        list=_list_settings(),
        api={"base_url": "https://api.ponisha.ir/api/v1", "my_bids_path": "/users/me/bids"},
    )

    projects = await source.fetch_projects()

    assert len(projects) == 2
    assert not bids.called
    await source.aclose()


@respx.mock
async def test_own_bid_request_failure_does_not_break_the_list():
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=PAGE))
    respx.get(BIDS_URL).mock(return_value=httpx.Response(500))
    source = _source(
        list=_list_settings(),
        api={"base_url": "https://api.ponisha.ir/api/v1", "my_bids_path": "/users/me/bids"},
    )

    projects = await source.fetch_projects()

    assert len(projects) == 2  # an unknown own-bid list must not hide every project
    await source.aclose()
