"""Every site's failed bid ends as one plain Persian explanation and the right pipeline action."""

from __future__ import annotations

import pytest

from bidpilot.error_analyzer import ACCOUNT_STOP_CATEGORIES, AUTH_CATEGORIES, analyze_error
from bidpilot.models import SubmissionResult, SubmissionStatus
from bidpilot.pipeline import BidPipeline


@pytest.mark.parametrize(
    ("message", "code", "category"),
    [
        ("صفحه پروژه در حالت مهمان (بدون نشست) باز شد", "not_logged_in", "auth_expired"),
        ("هر چیزی", "login_required", "auth_expired"),
        ("کارفرما پیشنهاد موردنظرش را انتخاب کرده است", "", "project_closed"),
        ("لطفاً کپچا را حل کنید", "", "captcha"),
        ("خطا", "captcha_detected", "captcha"),
        ("HTTP 429 Too Many Requests", "", "rate_limited"),
        ("حساب شما مسدود شده است", "", "account_blocked"),
        ("لطفاً پروفایل خود را تکمیل کنید", "", "profile_incomplete"),
        ("اطلاعات تماس در متن مجاز نیست", "", "text_rejected"),
        ("مبلغ خارج از بازه مجاز است", "", "amount_rejected"),
        ("اشتراک شما به پایان رسید", "", "subscription_expired"),
        ("اعتبار شما کافی نیست", "", "insufficient_credit"),
        ("سقف ارسال روزانه تمام شد", "", "daily_limit"),
        ("دکمه ارسال پیدا نشد", "", "submit_button_missing"),
        ("x", "proposal_trigger_not_found", "form_changed"),
    ],
)
def test_failures_are_classified_from_text_or_reason_code(message, code, category):
    analysis = analyze_error(message, reason_code=code)
    assert analysis["category"] == category
    assert analysis["title"] and analysis["action"]


def test_unknown_stays_unknown_so_the_ai_fallback_still_runs():
    assert analyze_error("یک پیام کاملاً ناشناخته")["category"] == "unknown"


def test_which_categories_stop_a_whole_site():
    assert AUTH_CATEGORIES == {"auth_expired"}
    assert {
        "subscription_expired",
        "insufficient_credit",
        "daily_limit",
        "account_blocked",
    } <= ACCOUNT_STOP_CATEGORIES
    assert "project_closed" not in ACCOUNT_STOP_CATEGORIES and "text_rejected" not in ACCOUNT_STOP_CATEGORIES


def test_pipeline_only_classifies_failed_results():
    ok = SubmissionResult(status=SubmissionStatus.SUBMITTED, message="ok")
    assert BidPipeline._classify_failure(ok) is None
    bad = SubmissionResult(
        status=SubmissionStatus.FAILED, message="حالت مهمان", payload_debug={"reason_code": "not_logged_in"}
    )
    category, analysis, code = BidPipeline._classify_failure(bad)
    assert (category, code) == ("auth_expired", "not_logged_in") and analysis["action"]
