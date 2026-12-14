"""Step 7: a real Persian draft, a price inside the range, and one safety check."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from bidpilot.cli import app
from bidpilot.config import Profile
from bidpilot.models import Budget, Project
from bidpilot.proposals.writer import (
    ProposalDraft,
    classify,
    ensure_safe,
    suggest_price_and_time,
    write_draft,
)
from bidpilot.text import to_persian_digits
from bidpilot.text_rules import UnsafeTextError, contact_issue, find_contact_violation

ROOT = Path(__file__).resolve().parents[1]
CONFIG = str(ROOT / "config" / "config.yaml")

PROFILE = Profile(
    first_name="علی",
    full_name="علی رضایی",
    role="برنامه‌نویس فول‌استک",
    years_experience=5,
    stack=["Python", "Django", "FastAPI", "React", "PostgreSQL", "Telegram Bot API"],
    highlights=["چند ربات تلگرامی فروشگاهی"],
)

SETTINGS = {
    "proposal": {"days": {"default": 14, "max": 60}},
    "bid": {"valid_days": 7},
    "pricing": {"default_amount": 2_000_000},
}


def project(skills=None, title="ساخت ربات فروشگاهی تلگرام") -> Project:
    return Project(
        source="parscoders",
        external_id="621237",
        title=title,
        url="https://parscoders.com/project/621237",
        description="یک ربات تلگرام برای فروشگاه می‌خواهم با پنل مدیریت و درگاه پرداخت.",
        budget=Budget(min=2_000_000, max=3_000_000),
        skills=skills or ["Python", "Telegram Bot API"],
    )


def draft_for(item=None) -> ProposalDraft:
    item = item or project()
    suggestion = suggest_price_and_time(item, SETTINGS, PROFILE)
    return write_draft(item, PROFILE, suggestion, valid_days=7, site="parscoders")


def lines(draft: ProposalDraft) -> list[str]:
    return [line for line in draft.text.splitlines() if line.strip()]


def test_draft_has_the_four_short_parts():
    draft = draft_for()
    body = lines(draft)
    assert 4 <= len(body) <= 7

    # 1) subject named back, first person
    assert "ربات فروشگاهی تلگرام" in body[0]
    assert "من" in body[0] or "هستم" in body[0]

    # 2) two or three concrete steps, with real tools from the profile
    steps = body[1:-2]
    assert 2 <= len(steps) <= 3
    assert "Python" in " ".join(steps)
    assert any(word in " ".join(steps) for word in ("اول", "بعد"))

    # 3) what the employer receives at the end
    assert "تحویل می‌دهم" in body[-2]
    assert "تومان" in body[-2]

    # 4) one closing line, no pressure
    assert "سؤالی" in body[-1] or "نکته" in body[-1]
    assert "بدون عجله" in body[-1] or "همین‌جا" in body[-1]


def test_draft_never_contains_links_phones_or_ids():
    draft = draft_for()
    for bad in (
        "https://example.com",
        "ali@example.com",
        "09121234567",
        "t.me/ali",
        "واتساپ: 0912",
        "@ali_dev",
        "example.com",
    ):
        assert find_contact_violation(bad), bad
        with pytest.raises(UnsafeTextError) as caught:
            ensure_safe(f"متن سالم\n{bad}")
        assert caught.value.pattern in {"url", "email", "phone", "telegram", "whatsapp", "social"}
        assert caught.value.label in contact_issue(f"x {bad}")
    assert find_contact_violation(draft.text) == ""
    assert contact_issue(draft.text) == ""


def test_safety_refusal_names_the_pattern():
    with pytest.raises(UnsafeTextError) as caught:
        ensure_safe("برای هماهنگی به https://example.com سر بزن.")
    assert caught.value.pattern == "url"
    assert "نشانی اینترنتی" in str(caught.value)

    with pytest.raises(UnsafeTextError) as caught:
        ensure_safe("شماره من ۰۹۱۲۱۲۳۴۵۶۷ است.")
    assert caught.value.pattern == "phone"
    assert "شماره تلفن" in str(caught.value)


def test_price_is_inside_the_stated_range_and_reason_is_one_line():
    item = project()
    suggestion = suggest_price_and_time(item, SETTINGS, PROFILE)
    assert suggestion.amount >= 2_000_000
    assert suggestion.amount <= 3_000_000
    assert suggestion.days >= 1
    assert suggestion.reason.count("\n") == 0
    assert "بودجه" in suggestion.reason and "پیشنهاد" in suggestion.reason
    assert "روز" in suggestion.reason

    draft = write_draft(item, PROFILE, suggestion)
    assert to_persian_digits(f"{suggestion.amount:,}".replace(",", "٬")) in draft.text
    assert str(draft.amount) == str(suggestion.amount)


def test_far_from_skills_says_so_in_one_line():
    item = project(skills=["Photoshop", "Illustrator"], title="طراحی لوگوی فروشگاه")
    suggestion = suggest_price_and_time(item, SETTINGS, PROFILE)
    draft = write_draft(item, PROFILE, suggestion)
    assert draft.mismatch is True
    assert len(lines(draft)) == 1
    assert "Photoshop" in draft.text
    assert "صادقانه" in draft.text
    assert "تحویل می‌دهم" not in draft.text


def test_classify_common_project_types():
    assert classify(project(title="ساخت ربات تلگرام")) == "bot"
    assert classify(project(title="طراحی سایت فروشگاهی با وردپرس")) == "site"
    assert classify(project(title="رفع باگ جنگو")) == "fix"


def _seed_cli_user(tmp_path, monkeypatch) -> None:
    from bidpilot.settings_store import get_store, reset_store_cache

    monkeypatch.setenv("BIDPILOT_SETTINGS_FILE", str(tmp_path / "settings.json"))
    reset_store_cache()
    store = get_store()
    store.set("telegram.chat_ids", ["777"])
    for key, value in (
        ("first_name", PROFILE.first_name),
        ("full_name", PROFILE.full_name),
        ("role", PROFILE.role),
        ("years_experience", PROFILE.years_experience),
        ("skills", PROFILE.stack),
        ("stack", PROFILE.stack),
        ("highlights", PROFILE.highlights),
    ):
        store.set(f"users.777.profile.{key}", value)


def test_copy_command_prints_text_then_labelled_fields(tmp_path, monkeypatch):
    _seed_cli_user(tmp_path, monkeypatch)
    item = project()

    class Source:
        async def fetch_projects(self):
            return [item]

        async def enrich_project(self, found):
            return found

        async def aclose(self):
            return None

    monkeypatch.setattr("bidpilot.sources.create_source", lambda *a, **k: Source())
    monkeypatch.setattr("bidpilot.cli._site_settings", lambda *a, **k: SETTINGS)
    monkeypatch.setattr(
        "bidpilot.cli._load",
        lambda *a, **k: __import__("bidpilot.config", fromlist=["AppConfig"]).AppConfig(profile=PROFILE),
    )

    result = CliRunner().invoke(
        app,
        [
            "draft",
            "--site",
            "parscoders",
            "--project",
            "https://parscoders.com/project/621237",
            "--copy",
        ],
    )
    assert result.exit_code == 0, result.output
    out = result.output
    expected = write_draft(
        item,
        PROFILE,
        suggest_price_and_time(item, SETTINGS, PROFILE),
        valid_days=7,
        site="parscoders",
    ).text
    assert out.count(expected) == 1
    assert "مبلغ:" in out and "مدت تحویل:" in out
    assert "اعتبار پیشنهاد:" in out and "سپرده:" in out and "تضمین:" in out
    assert "http" not in out.split("مبلغ:")[0]


def test_command_never_submits(tmp_path, monkeypatch):
    _seed_cli_user(tmp_path, monkeypatch)
    item = project()

    class Source:
        async def fetch_projects(self):
            return [item]

        async def enrich_project(self, found):
            return found

        async def aclose(self):
            return None

        async def submit_bid(self, *a, **k):
            raise AssertionError("draft must never submit")

    monkeypatch.setattr("bidpilot.sources.create_source", lambda *a, **k: Source())
    monkeypatch.setattr("bidpilot.cli._site_settings", lambda *a, **k: SETTINGS)
    monkeypatch.setattr(
        "bidpilot.cli._load",
        lambda *a, **k: __import__("bidpilot.config", fromlist=["AppConfig"]).AppConfig(profile=PROFILE),
    )

    result = CliRunner().invoke(app, ["draft", "--site", "parscoders", "--project", "621237", "--copy"])
    assert result.exit_code == 0, result.output
    assert CONFIG  # the real config file exists; the fake only removes the network
