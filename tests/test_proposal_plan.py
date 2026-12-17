"""Every value a proposal sends is decided and checked before any click.

A refused plan never reaches the browser: the amount, delivery days and text
are validated here, including the contact-detail ban that Ponisha enforces.
"""

from __future__ import annotations

import pytest

from bidpilot.models import Budget, Project
from bidpilot.proposals.plan import (
    ProposalPlan,
    ProposalSettings,
    build_plan,
    plan_amount,
    plan_days,
    should_skip,
    validate_plan,
)
from bidpilot.sources.ponisha.text_rules import find_contact_violation

SETTINGS = {
    "amount": {
        "mode": "clamp_to_budget",
        "min": 500000,
        "max": 200000000,
        "respect_project_range": True,
    },
    "days": {"default": 14, "max": 60},
    "description": {"max_chars": 400},
    "limits": {"max_bids_on_project": 50, "min_budget": 0},
    "validation": {"min_description_chars": 20, "refuse_contact_details": True},
}

GOOD_TEXT = "سلام، این پروژه را با تجربه‌ی کافی انجام می‌دهم و زمان‌بندی روشنی دارم."


def project(**overrides) -> Project:
    data = {
        "source": "ponisha",
        "external_id": "765671",
        "title": "طراحی ربات تلگرام",
        "skills": ["پایتون (Python)", "جنگو (Django)"],
        "budget": Budget(min=2_000_000, max=9_000_000),
        "raw": {"project_bids_count": 7},
    }
    data.update(overrides)
    return Project(**data)


def settings(**overrides) -> ProposalSettings:
    cfg = {key: (dict(value) if isinstance(value, dict) else value) for key, value in SETTINGS.items()}
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(cfg.get(key), dict):
            cfg[key] = {**cfg[key], **value}
        else:
            cfg[key] = value
    return ProposalSettings.from_settings(cfg)


# ------------------------------------------------------------------- amount
def test_clamp_keeps_the_amount_inside_the_project_range():
    assert plan_amount(settings(), project(), 1_000) == 2_000_000
    assert plan_amount(settings(), project(), 99_000_000) == 9_000_000
    assert plan_amount(settings(), project(), 5_000_000) == 5_000_000


def test_percent_of_budget_uses_the_project_ceiling():
    cfg = settings(amount={"mode": "percent_of_budget", "percent_of_budget": 0.8})
    assert plan_amount(cfg, project(), 0) == 7_200_000


def test_fixed_amount_is_used_but_never_leaves_the_range():
    cfg = settings(amount={"mode": "fixed", "fixed": 3_000_000})
    assert plan_amount(cfg, project(), 1) == 3_000_000
    assert plan_amount(settings(amount={"mode": "fixed", "fixed": 500}), project(), 1) == 2_000_000


# -------------------------------------------------------------------- days
def test_days_default_and_override():
    assert plan_days(settings(), None) == 14
    assert plan_days(settings(), 21) == 21


# -------------------------------------------------------------- refusals
def _refusal(plan: ProposalPlan, cfg: ProposalSettings | None = None, **kwargs) -> list[str]:
    return validate_plan(plan, cfg or settings(), kwargs.pop("project", project()), **kwargs)


def test_amount_below_the_project_floor_is_refused():
    plan = ProposalPlan(amount=1_000_000, days=14, description=GOOD_TEXT)
    errors = _refusal(plan)
    assert any("کف بودجه" in error for error in errors)


def test_amount_above_the_project_ceiling_is_refused():
    plan = ProposalPlan(amount=12_000_000, days=14, description=GOOD_TEXT)
    errors = _refusal(plan)
    assert any("سقف بودجه" in error for error in errors)


def test_amount_below_the_configured_floor_is_refused():
    cfg = settings(amount={"min": 3_000_000})
    plan = ProposalPlan(amount=2_500_000, days=14, description=GOOD_TEXT)
    errors = _refusal(plan, cfg)
    assert any("حداقل" in error for error in errors)


def test_zero_days_is_refused():
    plan = ProposalPlan(amount=5_000_000, days=0, description=GOOD_TEXT)
    assert any("زمان تحویل صفر" in error for error in _refusal(plan))


def test_days_above_the_cap_are_refused():
    plan = ProposalPlan(amount=5_000_000, days=61, description=GOOD_TEXT)
    assert any("بیشتر" in error for error in _refusal(plan))


def test_empty_description_is_refused():
    plan = ProposalPlan(amount=5_000_000, days=14, description="   ")
    assert any("خالی" in error for error in _refusal(plan))


def test_too_short_description_is_refused():
    plan = ProposalPlan(amount=5_000_000, days=14, description="سلام")
    assert any("کوتاه" in error for error in _refusal(plan))


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("تماس با من: 09121234567", "mobile"),
        ("شماره‌ی ثابت 021-88776655", "landline"),
        ("ایمیل من ali@example.com است", "email"),
        ("در تلگرام پیام بده", "telegram"),
        ("https://example.com/portfolio", "url"),
        ("واتساپ من فعال است", "whatsapp"),
        ("آیدی من @example_user است", "social"),
    ],
)
def test_contact_details_in_the_description_are_refused(text, kind):
    assert find_contact_violation(text) == kind
    plan = ProposalPlan(amount=5_000_000, days=14, description=f"{GOOD_TEXT} {text}")
    errors = _refusal(plan, extra_issues=["متن پیشنهاد اطلاعات تماس دارد"])
    assert any("تماس" in error for error in errors)


def test_persian_digits_in_a_phone_number_are_still_caught():
    assert find_contact_violation("شماره من ۰۹۱۲۱۲۳۴۵۶۷ است") == "mobile"


def test_a_clean_description_has_no_errors():
    plan = build_plan(settings(), project(), base_amount=5_000_000, base_days=14, base_description=GOOD_TEXT)
    assert plan.ok, plan.errors
    assert plan.amount == 5_000_000 and plan.days == 14


def test_featured_is_refused_unless_the_config_allows_it():
    plan = build_plan(settings(featured=True, featured_allowed=False), project(), base_description=GOOD_TEXT)
    # Asking for the paid option without permission is a refusal, never a
    # silent downgrade: the form is not opened at all.
    assert plan.featured is True
    assert plan.ok is False
    assert any("ویژه" in error for error in plan.errors)
    assert plan.notes  # the reason is visible to the user

    allowed = build_plan(
        settings(featured=True, featured_allowed=True), project(), base_description=GOOD_TEXT
    )
    assert allowed.featured is True and allowed.ok


def test_milestones_stay_off_by_default():
    assert build_plan(settings(), project(), base_description=GOOD_TEXT).milestones is False


# ------------------------------------------------------------ skip rules
def test_a_project_with_too_many_bids_is_skipped():
    cfg = settings(limits={"max_bids_on_project": 5})
    reason = should_skip(cfg, project(raw={"project_bids_count": 6}))
    assert "بیشتر" in reason


def test_a_project_under_the_budget_floor_is_skipped():
    cfg = settings(limits={"min_budget": 3_000_000})
    reason = should_skip(cfg, project())
    assert "کمتر" in reason
    assert should_skip(cfg, project(budget=Budget(min=4_000_000, max=9_000_000))) == ""


def test_unknown_bids_count_does_not_skip():
    assert should_skip(settings(), project(raw={})) == ""


def test_a_known_bid_is_refused():
    plan = ProposalPlan(amount=5_000_000, days=14, description=GOOD_TEXT)
    errors = validate_plan(plan, settings(), project(), already_bid=True)
    assert any("قبلاً" in error for error in errors)
