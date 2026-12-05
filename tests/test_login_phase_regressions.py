import asyncio

from bidpilot.sitepath import login_learner, login_runner
from bidpilot.sitepath.login_runner import LoginSession
from bidpilot.sitepath.login_schema import LoginPhase, parse_login_path


def run(coro):
    return asyncio.run(coro)


class _Locator:
    def __init__(self, count=1, details=None):
        self._count = count
        self.details = details or {}
        self.first = self

    async def count(self):
        return self._count

    async def evaluate(self, _script, _selectors):
        return self.details


class _Page:
    def __init__(self, counts=None, details=None):
        self.counts = counts or {}
        self.details = details or {}

    def locator(self, selector):
        return _Locator(self.counts.get(selector, 0), self.details)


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


def test_next_phase_retries_after_missing_or_ambiguous_selector(monkeypatch):
    answers = iter(
        [
            {
                "phase": {
                    "inputs": [{"kind": "otp", "label": "کد تایید", "selector": "#stale"}],
                    "submit_selector": "#continue",
                },
                "expects_more": False,
            },
            {
                "phase": {
                    "inputs": [{"kind": "otp", "label": "کد تایید", "selector": "#code"}],
                    "submit_selector": "#verify",
                },
                "expects_more": False,
            },
        ]
    )
    prompts = []

    async def fake_ask(_llm, prompt, _page, *, site=""):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr(login_learner, "_ask", fake_ask)
    page = _Page(counts={"#code": 1, "#verify": 1})

    async def go():
        phase, more, reason = await login_learner.describe_next_phase(page, object(), site="example")
        assert reason == "ok"
        assert more is False
        assert phase is not None
        assert phase.inputs[0].selector == "#code"
        assert len(prompts) == 2
        assert "exact selector" in prompts[1]
        assert "s field" in prompts[1]

    run(go())


def test_next_phase_rejects_non_unique_selector_and_retries(monkeypatch):
    answers = iter(
        [
            {
                "phase": {
                    "inputs": [{"kind": "otp", "label": "کد تایید", "selector": ".code"}],
                    "submit_selector": "#verify",
                }
            },
            {
                "phase": {
                    "inputs": [{"kind": "otp", "label": "کد تایید", "selector": "#code"}],
                    "submit_selector": "#verify",
                }
            },
        ]
    )

    async def fake_ask(_llm, _prompt, _page, *, site=""):
        return next(answers)

    monkeypatch.setattr(login_learner, "_ask", fake_ask)
    page = _Page(counts={".code": 2, "#code": 1, "#verify": 1})

    async def go():
        phase, _, reason = await login_learner.describe_next_phase(page, object(), site="example")
        assert reason == "ok"
        assert phase is not None
        assert phase.inputs[0].selector == "#code"

    run(go())


def test_unrecognized_expected_next_phase_is_structural_not_bad_login(monkeypatch):
    async def not_understood(_page, _llm, *, site=""):
        return None, False, "not_understood"

    monkeypatch.setattr(login_runner.ll, "describe_next_phase", not_understood)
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
        assert outcome.status == "structural"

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


def test_unknown_blocked_reason_is_structural_not_bad_login(monkeypatch):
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
        assert outcome.status == "structural"

    run(go())


def test_explicit_rejected_reason_remains_bad_login(monkeypatch):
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
        assert outcome.status == "bad_login"

    run(go())


def test_html_form_without_explicit_method_is_blocked_as_default_get():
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

    async def go():
        status, message = await session._phase_safety_check(phase)
        assert status == "unsafe_form"
        assert "POST" in message
        assert "GET" in message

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
