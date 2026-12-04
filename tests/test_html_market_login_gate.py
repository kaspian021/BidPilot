from __future__ import annotations

from types import SimpleNamespace

import pytest

from bidpilot.sources import html_market


def bare_source(*, verified: bool):
    source = object.__new__(html_market.HtmlMarketSource)
    source.name = "ponisha"
    source.settings = {"auth": {"mode": "cookie"}}
    source.credentials = SimpleNamespace(ready=True, verified_ready=verified)
    source._submit_called = False
    source.fail = lambda message: ("blocked", message)

    async def legacy(*_args, **_kwargs):
        source._submit_called = True
        return "submitted"

    source._submit_bid_builtin = legacy
    source._playbook_mode = lambda: "off"
    return source


def test_login_gate_requires_both_user_verified_session_and_shared_site_route(monkeypatch):
    monkeypatch.setattr(html_market, "site_credentials", lambda *a, **k: None, raising=False)
    from bidpilot import user_sites

    monkeypatch.setattr(user_sites, "site_login_path_ready", lambda site: True)
    source = bare_source(verified=False)
    ok, reason = source._verified_login_gate()
    assert not ok and "نشست شخصی" in reason

    source = bare_source(verified=True)
    monkeypatch.setattr(user_sites, "site_login_path_ready", lambda site: False)
    ok, reason = source._verified_login_gate()
    assert not ok and "مسیر ورود" in reason

    monkeypatch.setattr(user_sites, "site_login_path_ready", lambda site: True)
    ok, reason = source._verified_login_gate()
    assert ok and not reason


@pytest.mark.asyncio
async def test_submit_bid_stops_before_any_builtin_or_browser_fallback_when_route_is_paused(monkeypatch):
    from bidpilot import user_sites

    monkeypatch.setattr(user_sites, "site_login_path_ready", lambda site: False)
    source = bare_source(verified=True)

    result = await source.submit_bid(
        project=SimpleNamespace(),
        proposal=SimpleNamespace(text="test"),
        amount=100,
        delivery_days=3,
    )

    assert isinstance(result, tuple)
    assert result[0] == "blocked"
    assert "مسیر ورود" in result[1]
    assert source._submit_called is False



@pytest.mark.asyncio
async def test_live_fetch_projects_does_not_poll_a_site_while_login_route_is_paused(monkeypatch):
    from bidpilot import user_sites

    monkeypatch.setattr(user_sites, "site_login_path_ready", lambda site: False)
    source = bare_source(verified=True)
    source.config = SimpleNamespace(runtime=SimpleNamespace(live=True))
    source.discovery_mode = lambda: (_ for _ in ()).throw(AssertionError("must not fetch"))
    source.ai_discovery_enabled = lambda: True
    source.last_discovery_error = ""

    projects = await source.fetch_projects()

    assert projects == []
    assert "مسیر ورود" in source.last_discovery_error


@pytest.mark.asyncio
async def test_verify_session_can_prove_a_new_cookie_before_verified_flag_is_set(monkeypatch):
    from bidpilot import user_sites

    monkeypatch.setattr(user_sites, "site_login_path_ready", lambda site: True)
    source = bare_source(verified=False)
    source.settings["auth"].update(
        {"check_path": "/", "logged_in_markers": ["خروج از حساب"], "login_markers": ["ورود"]}
    )

    class Response:
        status_code = 200
        text = "<html><body>خروج از حساب</body></html>"
        url = "https://ponisha.ir/"

    class Client:
        async def get(self, path):
            return Response()

    async def fake_client():
        return Client()

    source.client = fake_client
    ok, message = await source.verify_session()

    assert ok
    assert "وارد حساب" in message
    # The adapter reports success; BotService persists verified=True only afterwards.
    assert source.credentials.verified_ready is False


@pytest.mark.asyncio
async def test_verify_session_still_requires_a_ready_shared_login_route(monkeypatch):
    from bidpilot import user_sites

    monkeypatch.setattr(user_sites, "site_login_path_ready", lambda site: False)
    source = bare_source(verified=False)
    ok, message = await source.verify_session()
    assert not ok
    assert "مسیر ورود" in message


def test_no_login_required_sites_do_not_need_a_shared_login_path(monkeypatch):
    from bidpilot import user_sites

    monkeypatch.setattr(user_sites, "site_login_path_ready", lambda site: False)
    source = bare_source(verified=False)
    source.settings = {"auth": {"mode": "none"}}
    ok, reason = source._verified_login_gate()
    assert ok and not reason
