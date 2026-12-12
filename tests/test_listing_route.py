"""Budget printed only on the list card, currency detection and the shared route profile."""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace

from bidpilot.config import Profile
from bidpilot.sitepath.route_profile import RouteProfile, RouteProfileStore, sanitize_list_url
from bidpilot.sources.discovery import DiscoveryAgent, digest_html
from bidpilot.sources.html_market import HtmlMarketSource
from bidpilot.sources.listing_budget import detect_currency, listing_budget

BASE = "https://ponisha.ir"
PROFILE = Profile(first_name="علی", full_name="علی", role="برنامه‌نویس", years_experience=3, stack=["Python"])

CARD_TEXT = "۱۴ روز و ۲۳ ساعت ۲ پیشنهاد از ۳۰,۰۰۰,۰۰۰ تا ۶۰,۰۰۰,۰۰۰ ترکیبی از قیمت و کیفیت اهمیت دارد."


def _card(pid: int, title: str, low: str, high: str) -> str:
    return (
        f'<div class="css-1a2b3c"><div class="css-9z8y7x">'
        f'<a class="css-t" href="/project/{pid}/slug-{pid}">{title}</a>'
        f"<span>۱۳ روز</span><span>۱۴ پیشنهاد</span>"
        f"<span>از {low} تا {high}</span>"
        f'<a href="/project/{pid}/slug-{pid}">مشاهده‌ی پروژه</a></div></div>'
    )


LIST = (
    "<html><head><title>پروژه‌ها</title></head><body><main><h1>پروژه‌های باز</h1>"
    + _card(901, "توسعه سامانه ثبت نام", "۳۰,۰۰۰,۰۰۰", "۶۰,۰۰۰,۰۰۰")
    + _card(902, "ربات بورس با پایتون", "۲,۰۰۰,۰۰۰", "۹,۰۰۰,۰۰۰")
    + _card(903, "بک اند ارسال سفارش", "۱۰,۰۰۰,۰۰۰", "۱۵,۰۰۰,۰۰۰")
    + "</main></body></html>"
)


def _detail(title: str) -> str:
    # exactly like the real Ponisha detail page: no budget anywhere
    return f"<html><head><title>{title}</title></head><body><h1>{title}</h1><p>{'شرح کامل پروژه و نیازمندی‌های کارفرما برای همکاری. ' * 3}{title}</p></body></html>"


# ----------------------------------------------------------------------------- parser
def test_unit_less_range_on_a_card_is_read_as_toman_and_ignores_other_numbers():
    budget = listing_budget(CARD_TEXT)
    assert (budget.min, budget.max) == (30_000_000, 60_000_000)


def test_rial_sites_are_converted_to_toman():
    budget = listing_budget(CARD_TEXT, currency="rial")
    assert (budget.min, budget.max) == (3_000_000, 6_000_000)
    assert listing_budget("۵,۰۰۰,۰۰۰ ریال").min == 500_000  # an explicit unit beats the site guess


def test_counters_and_foreign_currency_never_become_a_budget():
    assert listing_budget("۱,۲۳۴ بازدید ۳ پیشنهاد ۲ روز") is None
    assert listing_budget("از 500$ تا 900$", currency="usd") is None
    assert listing_budget("بودجه توافقی").negotiable


def test_currency_detection_says_when_it_is_only_a_guess():
    assert detect_currency(CARD_TEXT) == ("toman", True)
    assert detect_currency("از ۱,۰۰۰ تا ۲,۰۰۰ تومان") == ("toman", False)
    assert detect_currency("مبلغ ۱۰۰,۰۰۰ ریال") == ("rial", False)
    assert detect_currency("budget 500 USD")[0] == "usd"


def test_cards_are_split_per_project():
    page = digest_html(LIST, BASE + "/search/projects", base_url=BASE)
    assert set(page.cards) == {"901", "902", "903"}
    assert "60,000,000" in page.cards["901"] and "9,000,000" not in page.cards["901"]


# ----------------------------------------------------------------------------- discovery
class _Answer:
    def __init__(self, text: str) -> None:
        self.text = text
        self.truncated = False


class _LLM:
    async def complete(self, system, user, *, max_tokens=None, response_format=None):
        if "استخراج‌کننده" in system:
            title = re.search(r"# متن صفحه‌ی پروژه \((.*?)\)", user).group(1)
            data = {
                "is_project": True,
                "title": f"پروژه {title[-12:]}",
                "description": "شرح",
                "budget_text": "",
            }
            return _Answer(json.dumps(data, ensure_ascii=False))
        if "پروژه خوانده شد" in user:
            return _Answer(json.dumps({"action": "done"}))
        links = re.findall(r"^\[(\d+)\] (.*?) — /project/", user, re.M)
        return _Answer(json.dumps({"action": "collect", "links": [int(i) for i, _ in links]}))


def _run_agent(seed: str):
    pages = {"/search/projects": LIST}
    for pid, title in ((901, "الف"), (902, "ب"), (903, "ج")):
        pages[f"/project/{pid}/slug-{pid}"] = _detail(title)

    async def fetch(url: str) -> str:
        from urllib.parse import urlparse

        return pages[urlparse(url).path]

    agent = DiscoveryAgent(
        source_name="ponisha", base_url=BASE, fetch=fetch, llm=_LLM(), profile=PROFILE, seed_paths=[seed]
    )
    return asyncio.run(agent.discover())


def test_budget_comes_from_the_listing_card_when_the_project_page_has_none():
    result = _run_agent("/search/projects?filterSkillsByUserId=4277243")
    by_id = {p.external_id: p for p in result.projects}
    assert set(by_id) == {"901", "902", "903"}
    assert (by_id["901"].budget.min, by_id["901"].budget.max) == (30_000_000, 60_000_000)
    assert (by_id["902"].budget.min, by_id["902"].budget.max) == (2_000_000, 9_000_000)
    assert by_id["903"].raw["budget_origin"] == "listing_card"
    assert result.budget_where == "listing"
    assert (result.currency, result.currency_assumed) == ("toman", True)
    assert result.list_url.endswith("/search/projects?filterSkillsByUserId=4277243")


# ----------------------------------------------------------------------------- route profile
def test_personal_query_parameters_are_never_stored():
    path, dropped = sanitize_list_url(
        "https://ponisha.ir/search/projects?filterSkillsByUserId=4277243&keyword=py&page=2"
    )
    assert path == "/search/projects?keyword=py&page=2"
    assert dropped == ["filterSkillsByUserId"]
    assert sanitize_list_url("/project")[0] == "/project"
    assert sanitize_list_url("/x?ref=12345678")[0] == "/x"


def test_route_is_private_until_a_real_proposal_verifies_it(tmp_path):
    store = RouteProfileStore(tmp_path)
    store.save_candidate(RouteProfile(site="ponisha", list_path="/search/projects", owner_id="7"))
    assert store.usable("ponisha", "7") is not None
    assert store.usable("ponisha", "8") is None  # not yet proven: only its learner may use it
    assert not store.mark_verified("ponisha", owner_id="8")
    assert store.mark_verified("ponisha", owner_id="7")
    assert store.usable("ponisha", "8").verified  # now shared with everyone


def test_verified_route_is_not_overwritten_by_a_new_guess(tmp_path):
    store = RouteProfileStore(tmp_path)
    store.save_candidate(RouteProfile(site="s", list_path="/a", owner_id="1"))
    store.mark_verified("s", owner_id="1")
    assert not store.save_candidate(RouteProfile(site="s", list_path="/b", owner_id="2"))
    assert store.get("s").list_path == "/a"


def test_broken_route_file_is_ignored(tmp_path):
    (tmp_path / "s.route.json").write_text("{not json", encoding="utf-8")
    assert RouteProfileStore(tmp_path).get("s") is None
    (tmp_path / "s.route.json").write_text('{"list_path": "http://evil"}', encoding="utf-8")
    assert RouteProfileStore(tmp_path).get("s") is None


def test_market_source_saves_the_learned_route_without_personal_data(tmp_path):
    store = RouteProfileStore(tmp_path)
    stub = SimpleNamespace(name="ponisha", _playbook_owner_id="7", _route_store=lambda: store)
    result = SimpleNamespace(
        list_url="https://ponisha.ir/search/projects?filterSkillsByUserId=4277243",
        budget_where="listing",
        currency="toman",
        currency_assumed=True,
    )
    HtmlMarketSource._remember_route(stub, result, None)
    saved = store.get("ponisha")
    assert saved.list_path == "/search/projects"
    assert saved.personal_params == ["filterSkillsByUserId"]
    assert (saved.budget_where, saved.currency, saved.currency_assumed, saved.verified) == (
        "listing",
        "toman",
        True,
        False,
    )
    assert "4277243" not in (tmp_path / "ponisha.route.json").read_text(encoding="utf-8")
