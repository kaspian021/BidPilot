"""Ponisha list card parsing against a real captured card (selectors in config.yaml)."""

from pathlib import Path

import yaml

from bidpilot.sources.html_parser import parse_list_page

ROOT = Path(__file__).resolve().parents[1]
CFG = yaml.safe_load((ROOT / "src/bidpilot/sources/ponisha/config.yaml").read_text(encoding="utf-8"))["list"]
HTML = (ROOT / "tests/fixtures/ponisha_card.html").read_text(encoding="utf-8")


def _parse(html):
    return parse_list_page(html, CFG, "ponisha", "https://ponisha.ir")


def test_real_card_gives_title_budget_skills_and_id():
    (project,) = _parse(HTML)
    assert project.title.startswith("پیاده‌سازی و اعتبارسنجی")
    assert project.budget.lower == project.budget.upper == 25_000_000
    assert project.skills == ["پایتون (Python)", "داده کاوی", "داده کاوی (Data Mining)"]
    assert "/project/765971/" in project.url


def test_budget_range_text_is_read_too():
    html = HTML.replace("بودجه 25,000,000 تومان", "از 10,000,000 تا 60,000,000 تومان")
    (project,) = _parse(html)
    assert (project.budget.lower, project.budget.upper) == (10_000_000, 60_000_000)


def test_ponisha_uses_selectors_first_and_ignores_hashed_css_classes():
    assert (
        yaml.safe_load((ROOT / "src/bidpilot/sources/ponisha/config.yaml").read_text(encoding="utf-8"))[
            "discovery"
        ]["mode"]
        == "selectors_first"
    )
    assert not any("css-" in s for key in ("card_selectors",) for s in CFG[key])
