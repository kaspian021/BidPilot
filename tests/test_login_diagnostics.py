"""Clear, secret-free diagnostics for the login flow and honest messages to the user."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from bidpilot.sitecheck import SiteCheck
from bidpilot.sitepath.login_runner import (
    _input_shape_hint,
    normalize_login_value,
    sanitize_validation_text,
    value_shape,
)
from bidpilot.sources import html_market

# ------------------------------------------------------- typed value handling


@pytest.mark.parametrize(
    ("kind", "typed", "expected"),
    [
        ("identifier", "۰۹۱۲ ۳۴۵ ۶۷۸۹", "09123456789"),
        ("identifier", "0912-345-6789", "09123456789"),
        ("identifier", "‏٠٩١٢٣٤٥٦٧٨٩‌", "09123456789"),
        ("identifier", "+98 912 345 6789", "+989123456789"),
        ("otp", "۱۲ ۳۴ ۵۶", "123456"),
        ("otp", "123456", "123456"),
    ],
)
def test_numeric_identifiers_and_codes_are_normalised(kind, typed, expected):
    assert normalize_login_value(kind, typed) == expected


@pytest.mark.parametrize(
    ("kind", "typed"),
    [
        ("identifier", "Ali.Reza@example.com"),
        ("identifier", "user_name 12"),
        ("password", "۱۲۳ ۴۵۶"),  # a password is never rewritten
        ("password", " p@ss word "),
    ],
)
def test_non_numeric_values_and_passwords_are_never_rewritten(kind, typed):
    assert normalize_login_value(kind, typed) == typed


def test_value_shape_never_contains_the_value():
    shape = value_shape("9123456789")
    assert shape == {"length": 10, "digits_only": True, "has_plus": False}
    assert "9123456789" not in repr(shape)


def test_ten_digit_number_gets_the_leading_zero_hint():
    hint = _input_shape_hint({"identifier": {"length": 10, "digits_only": True}})
    assert "۱۱ رقم" in hint and "09" in hint
    assert _input_shape_hint({"identifier": {"length": 11, "digits_only": True}})  # still explains the length
    assert _input_shape_hint({"identifier": {"length": 12, "digits_only": False}}) == ""
    assert _input_shape_hint({}) == ""


def test_site_validation_text_never_echoes_long_digit_runs():
    text = sanitize_validation_text("شماره ۰۹۱۲۳۴۵۶۷۸۹ معتبر نیست")
    assert "09123456789" not in text and "۰۹۱۲۳۴۵۶۷۸۹" not in text
    assert "معتبر نیست" in text
    assert len(sanitize_validation_text("x" * 500)) <= 160


# ------------------------------------------------------------- SiteCheck text


def test_listing_failure_is_not_reported_as_a_failed_login():
    check = SiteCheck(
        "ponisha",
        "پونیشا",
        False,
        "ok\n⚠️ لیست خوانده نشد",
        session_ok=True,
        reason_code="session_ok_listing_unreadable",
    )
    assert "ورود تأیید شد" in check.title
    message = check.message()
    assert "دریافت پروژه‌ها فعلاً ممکن نشد" in message
    assert "/market" not in message  # the account itself is fine, do not send the user away
    assert "session_ok_listing_unreadable" not in message
    assert "ok\n" not in message


def test_rejected_session_message_hides_internal_reason_codes():
    check = SiteCheck("ponisha", "پونیشا", False, "x", reason_code="redirected_to_login_or_denied")
    assert "اتصال حساب کامل تأیید نشد" in check.title
    assert "/market" in check.message()
    assert "redirected_to_login_or_denied" not in check.message()


def test_successful_check_has_no_failure_code():
    check = SiteCheck("ponisha", "پونیشا", True, "ok", session_ok=True)
    assert "کد بررسی" not in check.message()


# ----------------------------------------------------------- verify_session


def make_source(handler, *, auth=None, allow_differential=False, verified=False):
    source = object.__new__(html_market.HtmlMarketSource)
    source.name = "newsite"
    source.settings = {
        "base_url": "https://newsite.example",
        "auth": auth or {"mode": "cookie", "check_path": "/dashboard", "require_auth_markers": True},
    }
    source.credentials = SimpleNamespace(ready=True, verified_ready=True, method="cookie", verified=verified)
    source.config = SimpleNamespace(runtime=SimpleNamespace(request_timeout_seconds=5, user_agent="t"))
    source._login_route_gate = lambda: (True, "")
    source._session_proven = False
    source.allow_differential_proof = allow_differential
    source.last_verify_report = {}
    source._client = httpx.AsyncClient(
        base_url="https://newsite.example",
        transport=httpx.MockTransport(handler),
        cookies={"pss-at": "token"},
        follow_redirects=True,
    )
    source._owned_client = True
    return source


def _anonymous_transport(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(html_market.httpx, "AsyncClient", factory)


@pytest.mark.asyncio
async def test_redirect_to_login_reports_cause_and_cookie_names_only():
    def handler(request):
        return (
            httpx.Response(302, headers={"location": "/users/login"})
            if request.url.path == "/dashboard"
            else httpx.Response(200, text="login")
        )

    source = make_source(handler)
    ok, _ = await source.verify_session()

    report = source.last_verify_report
    assert not ok and report["reason_code"] == "redirected_to_login_or_denied"
    assert report["final_path"] == "/users/login"
    assert report["cookie_names_sent"] == ["pss-at"]
    assert "token" not in repr(report)  # cookie values never reach diagnostics


@pytest.mark.asyncio
async def test_client_rendered_page_without_markers_is_explained_not_guessed():
    shell = '<html><body><div id="__next"></div><script id="__NEXT_DATA__">{}</script></body></html>'
    source = make_source(lambda request: httpx.Response(200, text=shell))
    source.settings["auth"]["logged_in_markers"] = ["خروج"]

    ok, _ = await source.verify_session()

    report = source.last_verify_report
    assert not ok and report["reason_code"] == "no_logged_in_marker_found"
    assert report["next_js_shell"] is True
    assert report["visible_text_chars"] == 0


@pytest.mark.asyncio
async def test_marker_proves_session_and_marks_it_proven():
    source = make_source(lambda request: httpx.Response(200, text="<p>خروج از حساب</p>"))
    source.settings["auth"]["logged_in_markers"] = ["خروج"]

    ok, _ = await source.verify_session()

    assert ok and source._session_proven
    assert source.last_verify_report["reason_code"] == "logged_in_marker_present"


@pytest.mark.asyncio
async def test_anonymous_comparison_accepts_only_right_after_browser_proof(monkeypatch):
    shell = "<html><body><div id='__next'></div></body></html>"

    def authed(request):
        return httpx.Response(200, text=shell)

    def anonymous(request):
        return (
            httpx.Response(302, headers={"location": "/users/login"})
            if request.url.path == "/dashboard"
            else httpx.Response(200, text="login")
        )

    # build the cookie-carrying clients first; only the later anonymous probe is redirected
    proven = make_source(authed, allow_differential=True)
    unproven = make_source(authed, allow_differential=False)
    unproven.credentials.verified = False
    _anonymous_transport(monkeypatch, anonymous)

    ok, _ = await proven.verify_session()
    assert ok and proven.last_verify_report["reason_code"] == "accepted_by_anonymous_comparison"
    assert proven._session_proven  # differential proof must permit same-user cookie refresh

    ok, _ = await unproven.verify_session()
    assert not ok and unproven.last_verify_report["reason_code"] == "no_logged_in_marker_found"


@pytest.mark.asyncio
async def test_public_page_is_not_accepted_by_the_comparison(monkeypatch):
    page = "<html><body>public</body></html>"
    source = make_source(lambda request: httpx.Response(200, text=page), allow_differential=True)
    _anonymous_transport(monkeypatch, lambda request: httpx.Response(200, text=page))
    ok, _ = await source.verify_session()

    assert not ok
    assert source.last_verify_report["reason_code"] == "no_logged_in_marker_found"
    assert source.last_verify_report["anonymous_comparison"] == "inconclusive"


@pytest.mark.asyncio
async def test_anonymous_probe_never_sends_the_users_credentials(monkeypatch):
    seen = {}

    def anonymous(request):
        seen["headers"] = dict(request.headers)
        return httpx.Response(401)

    source = make_source(lambda request: httpx.Response(200, text="<html></html>"), allow_differential=True)
    source.credentials = SimpleNamespace(
        ready=True,
        verified_ready=True,
        method="cookie",
        verified=True,
        headers={"Authorization": "Bearer SECRET", "Cookie": "pss-at=SECRET"},
    )
    _anonymous_transport(monkeypatch, anonymous)

    rejected, info = await source._anonymous_rejected("/dashboard")

    assert rejected and info["anonymous_status"] == 401
    assert "authorization" not in seen["headers"] and "cookie" not in seen["headers"]
    assert "SECRET" not in repr(seen["headers"])


@pytest.mark.asyncio
async def test_previously_verified_session_is_revalidated_without_asking_for_login_again(monkeypatch):
    """/run and /market re-check the stored session; a client-rendered site must not bounce the user."""
    shell = "<html><body><div id='__next'></div></body></html>"

    def anonymous(request):
        return (
            httpx.Response(302, headers={"location": "/users/login"})
            if request.url.path == "/dashboard"
            else httpx.Response(200, text="login")
        )

    source = make_source(
        lambda request: httpx.Response(200, text=shell), allow_differential=False, verified=True
    )
    _anonymous_transport(monkeypatch, anonymous)

    ok, _ = await source.verify_session()

    assert ok
    assert source.last_verify_report["reason_code"] == "accepted_by_anonymous_comparison"


@pytest.mark.asyncio
async def test_expired_verified_session_is_still_rejected(monkeypatch):
    """The comparison is live: once the server treats the cookie like no cookie, the proof is gone."""
    shell = "<html><body><div id='__next'></div></body></html>"
    same = lambda request: httpx.Response(200, text=shell)  # noqa: E731 - cookie makes no difference
    source = make_source(same, allow_differential=False, verified=True)
    _anonymous_transport(monkeypatch, same)

    ok, _ = await source.verify_session()

    assert not ok
    assert source.last_verify_report["reason_code"] == "no_logged_in_marker_found"
