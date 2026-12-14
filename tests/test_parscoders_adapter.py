"""Integration tests for the Parscoders adapter using mocked HTTP (respx).

These run without touching the real site: they verify the whole request/response
contract (listing -> detail enrichment -> form submit -> success detection).
"""

from pathlib import Path

import httpx
import pytest
import respx

from bidpilot.config import AppConfig, Profile, RuntimeConfig, Secrets
from bidpilot.credentials import SiteCredentials
from bidpilot.models import Budget, Project, Proposal, SubmissionResult, SubmissionStatus
from bidpilot.sources.base import SourceError
from bidpilot.sources.parscoders.adapter import ParscodersSource


@pytest.fixture(autouse=True)
def _allow_adapter_contract_tests_to_reach_the_http_form(monkeypatch):
    """These tests cover the adapter's HTTP/form contract, not the login-path gate."""
    from bidpilot.sources.html_market import HtmlMarketSource

    monkeypatch.setattr(HtmlMarketSource, "_verified_login_gate", lambda self: (True, ""))


FIXTURES = Path(__file__).parent / "fixtures"
LIST_HTML = (FIXTURES / "sample_list.html").read_text(encoding="utf-8")
PROJECT_HTML = (FIXTURES / "sample_project.html").read_text(encoding="utf-8")


def make_config() -> AppConfig:
    return AppConfig(
        profile=Profile(first_name="محمد", full_name="محمد رضایی"),
        runtime=RuntimeConfig(submit_mode="live", request_timeout_seconds=5),
        sources=[{"type": "parscoders", "settings": {"list": {"fetch_details": False}}}],
    )


def make_source(**settings) -> ParscodersSource:
    # These tests cover the HTTP/form contract; proposal text rules are tested in test_site_parity.py.
    settings.setdefault("proposal", {"validation": {"min_description_chars": 0}})
    # The real POST is gated behind this flag; these tests exercise that POST.
    bid = dict(settings.get("bid") or {})
    bid["live_submit"] = False
    settings["bid"] = bid
    return ParscodersSource(settings=settings, config=make_config(), secrets=Secrets(_env_file=None))


@respx.mock
async def test_fetch_projects_from_listing():
    respx.get("https://parscoders.com/project/list").mock(return_value=httpx.Response(200, text=LIST_HTML))
    source = make_source()

    projects = await source.fetch_projects()
    assert len(projects) == 3
    assert projects[0].source == "parscoders"
    assert {p.external_id for p in projects} == {"12345", "12346", "12347"}
    await source.aclose()


@respx.mock
async def test_fetch_enriches_from_detail_page():
    respx.get("https://parscoders.com/project/list").mock(return_value=httpx.Response(200, text=LIST_HTML))
    detail_route = respx.get(url__regex=r"https://parscoders\.com/project/\d+").mock(
        return_value=httpx.Response(200, text=PROJECT_HTML)
    )
    source = make_source(list={"detail_mode": "eager", "detail_concurrency": 2})

    projects = await source.fetch_projects()
    assert detail_route.call_count == 3
    first = next(p for p in projects if p.external_id == "12345")
    assert "زرین‌پال" in first.description
    assert first.employer == "کارفرمای نمونه"
    await source.aclose()


@pytest.mark.parametrize("requested_live_flag", [False, True])
@respx.mock
async def test_live_submission_is_disabled_even_when_a_stale_override_requests_it(requested_live_flag):
    get_route = respx.get("https://parscoders.com/project/12345").mock(
        return_value=httpx.Response(200, text=PROJECT_HTML)
    )
    post_route = respx.post(url__regex=r"https://parscoders\.com/.*").mock(
        return_value=httpx.Response(200, text="unexpected")
    )
    source = make_source(bid={"live_submit": requested_live_flag})
    project = Project(source="parscoders", external_id="12345", title="تست")

    assert source.settings["bid"]["live_submit"] is False
    assert source.live_submit_enabled() is False
    result = await source.submit_bid(project, Proposal(text="متن پیشنهادی"), 500_000, 14)

    assert result.status is SubmissionStatus.SKIPPED
    assert result.payload_debug["reason_code"] == "submit_not_confirmed"
    assert result.payload_debug.get("request_sent") is not True
    assert get_route.call_count == 0
    assert post_route.call_count == 0
    await source.aclose()


@respx.mock
async def test_healthcheck_reports_when_selectors_find_nothing():
    respx.get("https://parscoders.com/project/list").mock(
        return_value=httpx.Response(200, text="<html><body>هیچ پروژه‌ای نیست</body></html>")
    )
    source = make_source()
    ok, message = await source.healthcheck()
    assert ok is False and "سلکتور" in message
    await source.aclose()


@respx.mock
async def test_submit_bid_detects_proposal_action_gated_by_login():
    page = """
    <html><head><title>Project</title></head><body>
      <a href="/login">ارسال پیشنهاد</a>
      <form id="search-form">
        <input type="text" name="q">
        <button type="submit">جستجو</button>
      </form>
    </body></html>
    """
    respx.get("https://parscoders.com/project/12345").mock(return_value=httpx.Response(200, text=page))
    post_route = respx.post("https://parscoders.com/project/12345").mock(
        return_value=httpx.Response(200, text="unexpected")
    )
    source = make_source()
    source._session_cookies = {"PHPSESSID": "session-value"}

    project = Project(source="parscoders", external_id="12345", title="تست")
    result = await source.submit_bid(project, Proposal(text="سلام"), 500_000, 14)

    assert result.status.value == "failed"
    assert "مسیر ورود" in result.message
    assert post_route.call_count == 0
    await source.aclose()


@respx.mock
async def test_verify_session_does_not_treat_generic_account_text_as_login_proof():
    login_page = """
    <html><body>
      <a>حساب کاربری</a>
      <a>ورود به حساب</a>
      <div>فراموشی رمز</div>
    </body></html>
    """
    respx.get("https://parscoders.com/dashboard").mock(return_value=httpx.Response(200, text=login_page))
    source = make_source()
    source.credentials = SiteCredentials(site="parscoders", method="cookie", cookie="PHPSESSID=session-value")

    ok, message = await source.verify_session()

    assert ok is False
    assert "ورود" in message or "کوکی" in message
    await source.aclose()


@respx.mock
async def test_get_html_retries_transient_server_disconnect():
    calls = {"count": 0}

    def flaky_response(request):
        calls["count"] += 1
        if calls["count"] == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response")
        return httpx.Response(200, text="<html>ok</html>")

    route = respx.get("https://parscoders.com/project").mock(side_effect=flaky_response)
    source = make_source()

    html = await source.get_html("/project")

    assert html == "<html>ok</html>"
    assert route.call_count == 2
    await source.aclose()


@respx.mock
async def test_get_html_reports_exception_type_when_transport_error_message_is_empty():
    def always_disconnect(request):
        raise httpx.RemoteProtocolError("")

    route = respx.get("https://parscoders.com/project").mock(side_effect=always_disconnect)
    source = make_source()

    with pytest.raises(SourceError) as raised:
        await source.get_html("/project")

    assert route.call_count == 3
    assert "RemoteProtocolError" in str(raised.value)
    await source.aclose()


@respx.mock
async def test_detail_html_is_cached_between_poll_cycles():
    list_route = respx.get("https://parscoders.com/project/list").mock(
        return_value=httpx.Response(200, text=LIST_HTML)
    )
    detail_route = respx.get(url__regex=r"https://parscoders[.]com/project/[0-9]+").mock(
        return_value=httpx.Response(200, text=PROJECT_HTML)
    )
    source = make_source(list={"detail_mode": "eager", "detail_concurrency": 2})

    first = await source.fetch_projects()
    second = await source.fetch_projects()

    assert len(first) == 3 and len(second) == 3
    assert list_route.call_count == 2
    assert detail_route.call_count == 3
    await source.aclose()
