import asyncio
import logging

from bidpilot.sitepath import login_learner, login_runner
from bidpilot.sitepath.login_runner import LoginSession
from bidpilot.sitepath.login_schema import LoginPhase, parse_login_path


def run(coro):
    return asyncio.run(coro)


class _Locator:
    def __init__(self, count=1, details=None, evaluate_calls=None):
        self._count = count
        self.details = details or {}
        self.evaluate_calls = evaluate_calls if evaluate_calls is not None else []
        self.first = self

    async def count(self):
        return self._count

    async def evaluate(self, script, _selectors=None):
        self.evaluate_calls.append(script)
        return self.details if _selectors is not None else True


class _Page:
    def __init__(self, counts=None, details=None):
        self.counts = counts or {}
        self.details = details or {}
        self.evaluate_calls = []

    def locator(self, selector):
        return _Locator(self.counts.get(selector, 0), self.details, self.evaluate_calls)


def _otp_path():
    return parse_login_path(
        {
            "login_path": "/login",
            "expects_more": True,
            "phases": [
                {
                    "inputs": [{"kind": "identifier", "label": "شناسه", "selector": "#identity"}],
                    "submit_selector": "#continue",
                }
            ],
        },
        site="example",
    )


def test_snapshot_exposes_exact_selectors_and_form_ownership_without_values():
    source = login_learner._SNAPSHOT_JS
    assert "item.s = selectorFor(el)" in source
    assert "item.f = forms.indexOf(el)" in source
    assert "const form = el.form || el.closest('form')" in source
    assert ".value" not in source
    # The script is embedded in an ordinary Python triple-quoted string. Keep
    # its only regular-expression escapes correctly doubled for JavaScript.
    assert r"split(/\s+/)" in source
    assert r"replace(/\n/g" not in source
    assert r"name.replace(/\\/g" not in source


def test_snapshot_falls_back_and_logs_primary_javascript_error(monkeypatch, caplog):
    class SnapshotPage:
        url = "https://example.test/login"
        frames = [object()]

        def is_closed(self):
            return False

        async def evaluate(self, script):
            if script == login_learner._SNAPSHOT_JS:
                raise RuntimeError("SyntaxError: broken primary collector")
            if script == login_learner._SNAPSHOT_FACTS_JS:
                return {
                    "ready_state": "complete",
                    "body_present": True,
                    "title_chars": 5,
                    "forms": 1,
                    "inputs": 1,
                    "buttons": 1,
                    "links": 0,
                    "visible_controls": 3,
                    "scripts": 2,
                    "frames": 0,
                }
            if script == login_learner._SNAPSHOT_FALLBACK_JS:
                return [
                    {"t": "input", "s": "html > body > form > input", "f": 0},
                    {"t": "button", "s": "html > body > form > button", "f": 0},
                ]
            raise AssertionError("unexpected page.evaluate script")

    async def page_context(_page):
        return {"path": "/login", "title": "Login", "notices": []}

    monkeypatch.setattr(login_learner.bs, "_page_context", page_context)
    caplog.set_level(logging.INFO, logger="bidpilot.event")

    async def go():
        result = await login_learner.snapshot(SnapshotPage(), site="example")
        assert '"s":"html > body > form > input"' in result
        assert '"s":"html > body > form > button"' in result
        assert "primary collector" not in result

    run(go())
    assert "LOGIN_SNAPSHOT_DOM_ERROR" in caplog.text
    assert "LOGIN_SNAPSHOT_FALLBACK_SUCCEEDED" in caplog.text
    assert "controls=2" in caplog.text


def test_empty_snapshot_stops_before_spending_an_llm_call(monkeypatch):
    async def no_captcha(_page):
        return False

    async def empty_snapshot(_page, *, site=""):
        return "path=/login title=Login notices=[]\n[]"

    class UnusedLLM:
        calls = 0

        async def complete(self, *_args, **_kwargs):
            self.calls += 1
            raise AssertionError("LLM must not be called for an empty DOM snapshot")

    monkeypatch.setattr(login_learner, "has_captcha", no_captcha)
    monkeypatch.setattr(login_learner, "snapshot", empty_snapshot)
    llm = UnusedLLM()

    async def go():
        outcome = await login_learner.describe_login_page(object(), llm, "example")
        assert outcome.path is None
        assert outcome.transient is True
        assert outcome.reason == "snapshot_empty"
        assert llm.calls == 0

    run(go())


def test_telegram_failure_notice_never_contains_internal_diagnostic_text():
    from bidpilot.sitepath.login_wizard import _user_facing_failure

    internal = "blocked:No visible login inputs or controls are present in the snapshot."
    for status in ("captcha", "external_auth", "unsafe_form", "structural", "transient", "failed"):
        notice = _user_facing_failure(status)
        assert internal not in notice
        assert "SyntaxError" not in notice
        assert "selector" not in notice.lower()


def test_spa_reused_input_is_detected_when_its_semantic_kind_changes(monkeypatch):
    from bidpilot.sitepath.login_runner import LoginSession
    from bidpilot.sitepath.login_schema import LoginPhase, parse_login_path

    path = parse_login_path(
        {
            "login_path": "/login",
            "expects_more": False,
            "phases": [
                {
                    "inputs": [{"kind": "identifier", "label": "شماره موبایل", "selector": "#step-input"}],
                    "submit_selector": "#continue",
                }
            ],
        },
        site="example",
    )
    next_phase = LoginPhase(
        inputs=[{"kind": "otp", "label": "کد تأیید", "selector": "#step-input"}],
        submit_selector="#verify",
    )
    session = LoginSession(site="example", base_url="https://example.test", path=path, llm=None)
    session._page = object()

    async def describe(_page, _llm, *, site=""):
        assert site == "example"
        return next_phase, False, "ok"

    async def safety(_phase):
        return "", ""

    monkeypatch.setattr(login_runner.ll, "describe_next_phase", describe)
    monkeypatch.setattr(session, "_phase_safety_check", safety)

    async def go():
        outcome = await session._next_screen(elapsed=2.0)
        assert outcome is not None
        assert outcome.status == "need_input"
        assert outcome.inputs[0].kind == "otp"
        assert session.phase == 1
        assert len(session.path.phases) == 2

    run(go())


def test_next_phase_uses_fresh_visible_dom_without_llm(monkeypatch):
    from bidpilot.sitepath import login_heuristics

    items = [
        {
            "t": "input",
            "type": "text",
            "name": "code",
            "autocomplete": "one-time-code",
            "s": "#code",
            "f": 0,
        },
        {"t": "button", "type": "submit", "x": "تأیید", "s": "#verify", "f": 0},
    ]

    async def visible(_page, _site):
        return items

    monkeypatch.setattr(login_heuristics, "_visible_items", visible)

    async def go():
        phase, more, reason = await login_learner.describe_next_phase(object(), object(), site="example")
        assert reason == "ok"
        assert more is False
        assert phase is not None
        assert phase.inputs[0].selector == "#code"
        assert phase.submit_selector == "#verify"

    run(go())


def test_next_phase_rejects_non_unique_selectors_from_dom_snapshot(monkeypatch):
    from bidpilot.sitepath import login_heuristics

    items = [
        {
            "t": "input",
            "type": "text",
            "name": "code",
            "autocomplete": "one-time-code",
            "s": ".code",
            "f": 0,
        },
        {
            "t": "input",
            "type": "text",
            "name": "backup-code",
            "autocomplete": "one-time-code",
            "s": ".code",
            "f": 0,
        },
        {"t": "button", "type": "submit", "x": "تأیید", "s": "#verify", "f": 0},
    ]

    async def visible(_page, _site):
        return items

    monkeypatch.setattr(login_heuristics, "_visible_items", visible)

    async def go():
        phase, _more, reason = await login_learner.describe_next_phase(object(), object(), site="example")
        assert phase is None
        assert reason == "no_next_phase"

    run(go())


def test_generic_visible_error_does_not_produce_bad_login(monkeypatch):
    session = LoginSession(
        site="example",
        base_url="https://example.test",
        path=_otp_path(),
    )
    session._page = type("Page", (), {"url": "https://example.test/login"})()

    async def no_captcha(_page):
        return False

    async def not_logged_in(_elapsed):
        return False

    async def generic_notice(_page):
        return ["خطا در دریافت اعلان"]

    async def no_next_screen(_elapsed):
        return None

    monkeypatch.setattr(login_runner, "_SETTLE_S", 0.1)
    monkeypatch.setattr(login_runner.ll, "has_captcha", no_captcha)
    monkeypatch.setattr(session, "_logged_in", not_logged_in)
    monkeypatch.setattr(login_runner.bs, "_visible_notices", generic_notice)
    monkeypatch.setattr(session, "_next_screen", no_next_screen)

    async def go():
        outcome = await session._after_submit()
        assert outcome.status == "transient"

    run(go())


def test_generic_errors_are_not_misclassified_as_bad_credentials():
    assert not login_runner._is_explicit_auth_rejection("خطا در برقراری ارتباط با سرور")
    assert not login_runner._is_explicit_auth_rejection("درخواست انجام نشد")
    assert not login_runner._is_explicit_auth_rejection("An unexpected error occurred")
    assert login_runner._is_explicit_auth_rejection("رمز عبور اشتباه است")
    assert login_runner._is_explicit_auth_rejection("کد تأیید نامعتبر است")
    assert login_runner._is_explicit_auth_rejection("Invalid password")


def test_unrecognized_expected_next_phase_is_transient_not_bad_login():
    session = LoginSession(
        site="example",
        base_url="https://example.test",
        path=_otp_path(),
        llm=None,
    )
    session._page = object()

    async def go():
        outcome = await session._next_screen(elapsed=2.0)
        assert outcome is not None
        assert outcome.status == "transient"

    run(go())


def test_next_phase_llm_failure_is_transient_not_bad_login(monkeypatch):
    async def llm_failure(_page, _llm, *, site=""):
        return None, False, "llm_error:TimeoutError"

    monkeypatch.setattr(login_runner.ll, "describe_next_phase", llm_failure)
    session = LoginSession(
        site="example",
        base_url="https://example.test",
        path=_otp_path(),
        llm=object(),
    )
    session._page = object()

    async def go():
        outcome = await session._next_screen(elapsed=2.0)
        assert outcome is not None
        assert outcome.status == "transient"

    run(go())


def test_form_ownership_mismatch_is_structural_but_external_action_is_unsafe():
    phase = LoginPhase(
        inputs=[{"kind": "identifier", "label": "شناسه", "selector": "#identity"}],
        submit_selector="#continue",
    )
    session = LoginSession(site="example", base_url="https://example.test", path=None)

    async def go():
        session._page = _Page(
            details={
                "action": "https://example.test/login",
                "method": "post",
                "target": "_self",
                "inputsSameForm": False,
            }
        )
        status, message = await session._phase_safety_check(phase)
        assert status == "structural"
        assert "متعلق به یک فرم" in message

        session._page = _Page(
            details={
                "action": "https://example.test/login",
                "method": "post",
                "target": "_self",
                "inputsSameForm": True,
                "submitUnique": False,
                "selectorsUnique": True,
            }
        )
        status, message = await session._phase_safety_check(phase)
        assert status == "structural"
        assert "یکتا" in message

        session._page = _Page(
            details={
                "action": "https://identity-provider.test/collect",
                "method": "post",
                "target": "_self",
                "inputsSameForm": True,
            }
        )
        status, message = await session._phase_safety_check(phase)
        assert status == "unsafe_form"
        assert "دامنه" in message

    run(go())


def test_unrecognized_next_phase_uses_safe_manual_fallback(monkeypatch):
    async def blocked_unrecognized(_page, _llm, *, site=""):
        return None, False, "blocked:unrecognized"

    monkeypatch.setattr(login_runner.ll, "describe_next_phase", blocked_unrecognized)
    session = LoginSession(
        site="example",
        base_url="https://example.test",
        path=_otp_path(),
        llm=object(),
    )
    session._page = object()

    async def go():
        outcome = await session._next_screen(elapsed=2.0)
        assert outcome is not None
        assert outcome.status == "transient"

    run(go())


def test_model_claimed_rejection_without_visible_notice_is_transient(monkeypatch, caplog):
    async def rejected(_page, _llm, *, site=""):
        return None, False, "blocked:rejected"

    monkeypatch.setattr(login_runner.ll, "describe_next_phase", rejected)
    session = LoginSession(
        site="example",
        base_url="https://example.test",
        path=_otp_path(),
        llm=object(),
    )
    session._page = object()

    async def go():
        outcome = await session._next_screen(elapsed=2.0)
        assert outcome is not None
        assert outcome.status == "transient"

    run(go())
    assert "LOGIN_RUNTIME_NEXT_PHASE_UNRECOGNIZED" in caplog.text


def test_default_get_form_is_allowed_but_credentials_in_the_resulting_url_are_blocked():
    phase = LoginPhase(
        inputs=[{"kind": "identifier", "label": "شناسه", "selector": "#identity"}],
        submit_selector="#continue",
    )
    session = LoginSession(site="example", base_url="https://example.test", path=None)
    session._page = _Page(
        details={
            "action": "https://example.test/login",
            "method": "",
            "target": "_self",
            "inputsSameForm": True,
        }
    )
    session._secrets = ["user@example.test", "1234"]

    async def go():
        status, message = await session._phase_safety_check(phase)
        assert status == ""
        assert message == ""
        assert session._leaks_secret("https://example.test/login?email=user%40example.test")
        assert session._leaks_secret("https://example.test/login?code=1234")
        assert not session._leaks_secret("https://example.test/login?theme=light")

    run(go())


def test_ambiguous_pre_click_selector_is_blocked_before_method_switch():
    phase = LoginPhase(
        pre_clicks=[".login-tab"],
        inputs=[{"kind": "identifier", "label": "شناسه", "selector": "#identity"}],
        submit_selector="#continue",
    )
    session = LoginSession(site="example", base_url="https://example.test", path=None)
    session._page = _Page(
        details={
            "action": "https://example.test/login",
            "method": "post",
            "target": "_self",
            "inputsSameForm": True,
            "submitUnique": True,
            "selectorsUnique": True,
            "preClicksUnique": False,
        }
    )

    async def go():
        status, message = await session._phase_safety_check(phase)
        assert status == "structural"
        assert "یکتا" in message

    run(go())


def test_expected_next_phase_without_llm_is_transient_not_bad_login():
    session = LoginSession(
        site="example",
        base_url="https://example.test",
        path=_otp_path(),
        llm=None,
    )
    session._page = object()

    async def go():
        outcome = await session._next_screen(elapsed=2.0)
        assert outcome is not None
        assert outcome.status == "transient"

    run(go())


def test_browser_diagnostic_locations_drop_query_and_token_like_path_segments():
    host, path = LoginSession._url_location(
        "https://cdn.example.test/assets/" + ("a" * 48) + "/login.js?token=private-query-token#fragment"
    )
    assert host == "cdn.example.test"
    assert path == "/assets/<redacted>/login.js"
    assert "private-query-token" not in path
    assert "fragment" not in path


def test_browser_diagnostics_log_blocked_external_scripts_without_url_secrets(monkeypatch):
    captured = []
    handlers = {}

    class FakePage:
        url = "https://market.example.test/login"

        def on(self, event_name, callback):
            handlers[event_name] = callback

    monkeypatch.setattr(
        login_runner.obs,
        "event",
        lambda name, level, **fields: captured.append((name, level, fields)),
    )
    session = LoginSession(site="market", base_url="https://market.example.test", path=None)
    session._page = FakePage()
    session._attach_browser_diagnostics()

    class FailedRequest:
        resource_type = "script"
        method = "GET"
        url = "https://cdn.example.test/assets/" + ("a" * 48) + ".js?token=private-query-token"

    class NotificationConsole:
        type = "error"
        location = {
            "url": "https://market.example.test/notification/get-notification-data",
            "lineNumber": 0,
            "columnNumber": 0,
        }

    handlers["console"](NotificationConsole())
    assert not any(item[0] == "login_browser_console" for item in captured)

    handlers["requestfailed"](FailedRequest())
    matches = [item for item in captured if item[0] == "login_browser_request_failed"]
    assert matches
    fields = matches[0][2]
    assert fields["host"] == "cdn.example.test"
    assert fields["same_site"] is False
    assert fields["resource_type"] == "script"
    assert "<redacted>" in fields["path"]
    assert "private-query-token" not in repr(captured)

    class SubmitRequest:
        resource_type = "xhr"
        method = "POST"
        url = "https://market.example.test/api/login?state=private-query-token"

        def is_navigation_request(self):
            return False

    session._monitor_external_auth = True
    handlers["request"](SubmitRequest())
    submit_events = [item for item in captured if item[0] == "login_browser_submit_request"]
    assert len(submit_events) == 1
    submit_fields = submit_events[0][2]
    assert submit_fields["method"] == "POST"
    assert submit_fields["path"] == "/api/login"
    assert submit_fields["resource_type"] == "xhr"
    assert "private-query-token" not in repr(submit_events)
    assert session._submit_request_count == 1
    attached_events = [item for item in captured if item[0] == "login_browser_diagnostics_attached"]
    assert len(attached_events) == 1
    assert attached_events[0][1] == logging.INFO
    assert attached_events[0][2]["site"] == "market"
    assert attached_events[0][2]["trace_id"].startswith("lg-")


def test_same_site_allows_only_configured_host_and_first_party_subdomains():
    assert login_runner.same_site(
        "https://api.ponisha.ir/api/v1/auth/login",
        "https://ponisha.ir",
    )
    assert login_runner.same_site("https://ponisha.ir/login", "https://www.ponisha.ir")
    assert not login_runner.same_site("https://identity-provider.test/login", "https://ponisha.ir")
    assert not login_runner.same_site("https://ponisha.ir.evil.test/login", "https://ponisha.ir")
    assert not login_runner.same_site("https://evilponisha.ir/login", "https://ponisha.ir")
    assert not login_runner.same_site("https://api.ponisha.ir:444/login", "https://ponisha.ir")


def test_external_request_guard_allows_first_party_api_but_blocks_external_auth():
    class Request:
        resource_type = "fetch"
        method = "POST"

        def __init__(self, url):
            self.url = url

        def is_navigation_request(self):
            return False

    class Route:
        def __init__(self, url):
            self.request = Request(url)
            self.continued = False
            self.aborted = False

        async def continue_(self):
            self.continued = True

        async def abort(self):
            self.aborted = True

    session = LoginSession(site="ponisha", base_url="https://ponisha.ir", path=None)
    session._monitor_external_auth = True
    first_party = Route("https://api.ponisha.ir/api/v1/auth/login")
    external = Route("https://identity-provider.test/oauth/authorize")

    async def go():
        await session._guard_external_request(first_party)
        assert first_party.continued is True
        assert first_party.aborted is False
        assert session._external_request_blocked is False

        await session._guard_external_request(external)
        assert external.aborted is True
        assert session._external_request_blocked is True

    run(go())


def test_each_new_input_screen_refreshes_the_user_response_deadline(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(login_runner.time, "monotonic", lambda: now[0])
    session = LoginSession(
        site="example",
        base_url="https://example.test",
        path=_otp_path(),
        timeout_s=240.0,
    )
    session.deadline = 110.0
    now[0] = 200.0
    assert session.expired is True

    outcome = session._need_input()
    assert outcome.status == "need_input"
    assert session.deadline == 440.0
    assert session.expired is False

    now[0] = 350.0
    session._need_input()
    assert session.deadline == 590.0


def test_same_login_form_is_logged_once_and_dom_probe_is_rate_limited(monkeypatch):
    from bidpilot.sitepath.login_schema import parse_login_path

    path = parse_login_path(
        {
            "login_path": "/login",
            "phases": [
                {
                    "inputs": [{"kind": "identifier", "label": "شناسه", "selector": "#identity"}],
                    "submit_selector": "#continue",
                }
            ],
        },
        site="example",
    )
    session = LoginSession(site="example", base_url="https://example.test", path=path)
    session._page = object()
    probes = []
    events = []

    async def same_form(_page, _llm, *, site=""):
        probes.append(site)
        return path.phases[0], False, "ok"

    monkeypatch.setattr(login_runner.ll, "describe_next_phase", same_form)
    monkeypatch.setattr(
        login_runner.obs,
        "event",
        lambda name, level, **fields: events.append((name, fields)),
    )

    async def go():
        assert await session._next_screen(elapsed=2.0) is None
        assert await session._next_screen(elapsed=2.5) is None
        assert await session._next_screen(elapsed=4.1) is None

    run(go())

    assert probes == ["example", "example"]
    same_form_events = [event for event in events if event[0] == "login_runtime_same_form_after_submit"]
    assert len(same_form_events) == 1


def test_submit_timeout_continues_observation_when_request_already_started(monkeypatch):
    from bidpilot.sitepath.login_runner import LoginOutcome
    from bidpilot.sitepath.login_schema import parse_login_path

    path = parse_login_path(
        {
            "login_path": "/login",
            "phases": [
                {
                    "inputs": [{"kind": "identifier", "label": "شناسه", "selector": "#identity"}],
                    "submit_selector": "#continue",
                }
            ],
        },
        site="example",
    )
    session = LoginSession(site="example", base_url="https://example.test", path=path)

    class Locator:
        first = None

        def __init__(self, is_submit=False):
            self.is_submit = is_submit
            self.first = self

        async def wait_for(self, **_kwargs):
            return None

        async def is_visible(self):
            return True

        async def count(self):
            return 1

        async def click(self, **_kwargs):
            if self.is_submit:
                session._submit_request_count = 1
                session._submit_request_method = "POST"
                session._submit_request_path = "/api/login"
                page.url = "https://example.test/dashboard"
                raise TimeoutError("click waited while the site navigated")

    class Page:
        url = "https://example.test/login"

        def locator(self, selector):
            return Locator(is_submit=selector == "#continue")

    page = Page()
    session._page = page

    async def safety(_phase):
        return "", ""

    async def fill(_page, _control, _logical_name, _value):
        return "fill"

    async def after_submit():
        return LoginOutcome("ok")

    monkeypatch.setattr(session, "_phase_safety_check", safety)
    monkeypatch.setattr(login_runner.bs, "_human_fill_input", fill)
    monkeypatch.setattr(session, "_after_submit", after_submit)

    async def go():
        outcome = await session.submit(["user@example.test"])
        assert outcome.status == "ok"

    run(go())


def test_submit_timeout_without_request_or_navigation_fails_closed(monkeypatch):
    from bidpilot.sitepath.login_schema import parse_login_path

    path = parse_login_path(
        {
            "login_path": "/login",
            "phases": [
                {
                    "inputs": [{"kind": "identifier", "label": "شناسه", "selector": "#identity"}],
                    "submit_selector": "#continue",
                }
            ],
        },
        site="example",
    )
    session = LoginSession(site="example", base_url="https://example.test", path=path)

    class Locator:
        first = None

        def __init__(self, is_submit=False):
            self.is_submit = is_submit
            self.first = self

        async def wait_for(self, **_kwargs):
            return None

        async def is_visible(self):
            return True

        async def count(self):
            return 1

        async def click(self, **_kwargs):
            if self.is_submit:
                raise TimeoutError("button never became actionable")

    class Page:
        url = "https://example.test/login"

        def locator(self, selector):
            return Locator(is_submit=selector == "#continue")

    session._page = Page()

    async def safety(_phase):
        return "", ""

    async def fill(_page, _control, _logical_name, _value):
        return "fill"

    monkeypatch.setattr(session, "_phase_safety_check", safety)
    monkeypatch.setattr(login_runner.bs, "_human_fill_input", fill)

    async def go():
        outcome = await session.submit(["user@example.test"])
        assert outcome.status == "structural"
        assert "قابل کلیک نبود" in outcome.message

    run(go())


class _LoginEvidenceLocator:
    first = None

    def __init__(self):
        self.first = self

    async def count(self):
        return 0

    async def is_visible(self):
        return False


class _LoginEvidenceContext:
    def __init__(self, cookies):
        self._cookies = cookies

    async def cookies(self):
        return list(self._cookies)


class _LoginEvidencePage:
    def __init__(self, *, url, body="", cookies=None):
        self.url = url
        self.body = body
        self.context = _LoginEvidenceContext(cookies or [])

    async def evaluate(self, script, *args):
        self.last_script = script
        self.last_args = args
        if args:
            return {
                "submit_present": True,
                "submit_visible": True,
                "submit_disabled": False,
                "submit_aria_disabled": False,
                "submit_enabled": True,
                "submit_tag": "button",
                "submit_type": "submit",
                "form_present": True,
                "form_method": "post",
                "required_invalid_count": 0,
                "captcha_widget_count": 1,
                "grecaptcha_available": False,
                "recaptcha_script_present": True,
            }
        return self.body

    def locator(self, _selector):
        return _LoginEvidenceLocator()


def test_redirect_without_auth_marker_or_changed_cookie_is_not_login_success():
    session = LoginSession(site="example", base_url="https://example.test", path=_otp_path())
    cookie = {"domain": "example.test", "path": "/", "name": "auth-session", "value": "same"}
    session._submit_cookie_snapshot = {("example.test", "/", "auth-session"): "same"}
    session._page = _LoginEvidencePage(
        url="https://example.test/dashboard",
        body="داشبورد",
        cookies=[cookie],
    )

    assert run(session._logged_in(1.0)) is False


def test_changed_first_party_auth_cookie_is_positive_login_candidate():
    session = LoginSession(site="example", base_url="https://example.test", path=_otp_path())
    session._submit_cookie_snapshot = {("example.test", "/", "auth-session"): "old"}
    session._page = _LoginEvidencePage(
        url="https://example.test/dashboard",
        body="داشبورد",
        cookies=[{"domain": "example.test", "path": "/", "name": "auth-session", "value": "new"}],
    )

    assert run(session._logged_in(1.0)) is True


def test_explicit_logout_marker_is_positive_login_evidence_without_cookie_change():
    path = _otp_path().model_copy(update={"logged_in_markers": ["خروج از حساب"]})
    session = LoginSession(site="example", base_url="https://example.test", path=path)
    session._submit_cookie_snapshot = {("example.test", "/", "auth-session"): "same"}
    session._page = _LoginEvidencePage(
        url="https://example.test/dashboard",
        body="داشبورد | خروج از حساب",
        cookies=[{"domain": "example.test", "path": "/", "name": "auth-session", "value": "same"}],
    )

    assert run(session._logged_in(1.0)) is True


def test_submit_state_diagnostics_are_redacted_and_report_captcha_readiness(monkeypatch):
    session = LoginSession(site="example", base_url="https://example.test", path=_otp_path())
    page = _LoginEvidencePage(url="https://example.test/login")
    session._page = page
    events = []

    def record_event(name, level, **fields):
        events.append((name, level, fields))

    monkeypatch.setattr(login_runner.obs, "event", record_event)

    async def go():
        await session._record_submit_state()

    run(go())
    assert events
    name, _level, fields = events[0]
    assert name == "login_submit_state_captured"
    assert fields["submit_enabled"] is True
    assert fields["captcha_widget_count"] == 1
    assert fields["grecaptcha_available"] is False
    assert fields["recaptcha_script_present"] is True
    assert "selector" not in fields
    assert "password" not in fields
    assert "value" not in fields
    assert page.last_args == ("#continue",)
    assert ".value" not in page.last_script
    assert "innerText" not in page.last_script


def test_external_request_guard_allows_only_official_recaptcha_resources(monkeypatch):
    class Request:
        method = "GET"

        def __init__(self, url, resource_type):
            self.url = url
            self.resource_type = resource_type

        def is_navigation_request(self):
            return self.resource_type == "document"

    class Route:
        def __init__(self, url, resource_type):
            self.request = Request(url, resource_type)
            self.continued = False
            self.aborted = False

        async def continue_(self):
            self.continued = True

        async def abort(self):
            self.aborted = True

    session = LoginSession(site="parscoders", base_url="https://parscoders.com", path=None)
    session._monitor_external_auth = True
    captured = []

    def record_event(name, level, **fields):
        captured.append((name, level, fields))

    monkeypatch.setattr(login_runner.obs, "event", record_event)

    allowed = [
        Route("https://www.google.com/recaptcha/api.js?render=public-site-key", "script"),
        Route("https://www.gstatic.com/recaptcha/releases/abc123/recaptcha__fa.js", "script"),
        Route("https://www.gstatic.com/recaptcha/releases/abc123/recaptcha__fa.js", "other"),
        Route("https://www.google.com/recaptcha/api2/anchor?ar=1", "document"),
        Route("https://www.gstatic.com/recaptcha/api2/logo_48.png", "image"),
        Route("https://fonts.gstatic.com/s/roboto/v48/roboto.woff2", "font"),
    ]
    blocked = [
        Route("https://www.google.com/unrelated.js", "script"),
        Route("https://www.google.com/recaptcha/api.js.evil", "script"),
        Route("https://www.google.com/recaptcha/api.js", "websocket"),
        Route("https://fonts.gstatic.com/s/roboto/v48/roboto.woff2", "script"),
        Route("https://fonts.gstatic.com/s/opensans/v1/font.woff2", "font"),
        Route("https://accounts.google.com/o/oauth2/v2/auth", "document"),
        Route("https://identity-provider.test/login", "document"),
    ]

    async def go():
        for route in allowed:
            await session._guard_external_request(route)
            assert route.continued is True
            assert route.aborted is False
            assert session._external_request_blocked is False

        for route in blocked:
            session._external_request_blocked = False
            await session._guard_external_request(route)
            assert route.aborted is True
            assert route.continued is False

        # A reCAPTCHA dependency is not treated as an external identity provider.
        assert session._external_request_blocked is True  # last blocked identity URL
        allow_events = [item for item in captured if item[0] == "login_browser_recaptcha_request_allowed"]
        assert len(allow_events) == len(allowed)
        assert all("query" not in item[2] for item in allow_events)
        assert "public-site-key" not in repr(allow_events)
        assert "ar=1" not in repr(allow_events)

    run(go())


def test_recaptcha_allowlist_rejects_non_https_and_untrusted_hosts():
    assert not login_runner._is_allowed_recaptcha_resource("http://www.google.com/recaptcha/api.js", "script")
    assert not login_runner._is_allowed_recaptcha_resource(
        "https://evil.google.com/recaptcha/api.js", "script"
    )
    assert not login_runner._is_allowed_recaptcha_resource(
        "https://www.google.com/evil/recaptcha/api.js", "script"
    )
    assert not login_runner._is_allowed_recaptcha_resource(
        "https://www.google.com/recaptcha/api.js.evil", "script"
    )
    assert not login_runner._is_allowed_recaptcha_resource(
        "https://www.gstatic.com/other/script.js", "script"
    )


def test_login_session_events_include_trace_id_and_python_callsite(caplog):
    session = LoginSession(site="example", base_url="https://example.test")
    caplog.set_level(logging.INFO, logger="bidpilot.event")

    session._event("login_trace_diagnostic_test", logging.INFO, stage="unit_test")

    assert session.trace_id.startswith("lg-")
    assert f"trace_id={session.trace_id}" in caplog.text
    assert "source_file=login_runner.py" in caplog.text
    assert "source_function=test_login_session_events_include_trace_id_and_python_callsite" in caplog.text
    assert "source_line=" in caplog.text
