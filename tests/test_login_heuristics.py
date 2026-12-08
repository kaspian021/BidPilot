from __future__ import annotations

import asyncio

from bidpilot.sitepath import login_heuristics as heuristics
from bidpilot.sitepath import login_learner
from bidpilot.sitepath.login_catalog import LoginMethodSummary


def _password_form():
    return [
        {
            "t": "input",
            "type": "text",
            "name": "email",
            "placeholder": "ایمیل یا نام کاربری",
            "s": "#email",
            "f": 0,
        },
        {
            "t": "input",
            "type": "password",
            "name": "password",
            "s": "#password",
            "f": 0,
        },
        {"t": "button", "type": "submit", "x": "ورود", "s": "#submit", "f": 0},
    ]


def test_detects_username_and_password_from_visible_form():
    candidates = heuristics._phase_candidates(_password_form())

    assert len(candidates) == 1
    phase, method_id, _, _ = candidates[0]
    assert method_id == "password"
    assert [item.kind for item in phase.inputs] == ["identifier", "password"]
    assert [item.label for item in phase.inputs] == ["آدرس ایمیل", "رمز عبور"]
    assert phase.submit_selector == "#submit"


def test_detects_one_time_code_from_label_and_autocomplete():
    items = [
        {
            "t": "input",
            "type": "text",
            "name": "verification",
            "autocomplete": "one-time-code",
            "s": "#verification",
            "f": 2,
        },
        {"t": "input", "type": "submit", "s": "#verify", "f": 2},
    ]

    candidates = heuristics._phase_candidates(items)

    assert len(candidates) == 1
    phase, method_id, _, _ = candidates[0]
    assert method_id == "otp"
    assert [item.kind for item in phase.inputs] == ["otp"]
    assert phase.submit_selector == "#verify"


def test_does_not_combine_controls_from_different_forms():
    items = [
        {
            "t": "input",
            "type": "text",
            "name": "email",
            "s": "#email",
            "f": 0,
        },
        {
            "t": "input",
            "type": "password",
            "name": "password",
            "s": "#password",
            "f": 1,
        },
        {"t": "button", "type": "submit", "x": "ورود", "s": "#submit", "f": 1},
    ]

    candidates = heuristics._phase_candidates(items)
    assert len(candidates) == 1
    phase, _method_id, _fields, _button = candidates[0]
    # The password-only form is a valid isolated follow-up screen, but the
    # identifier from form 0 must never be merged into form 1.
    assert [item.selector for item in phase.inputs] == ["#password"]


def test_discovers_alternative_sms_tab_without_llm(monkeypatch):
    items = _password_form() + [
        {
            "t": "button",
            "role": "tab",
            "x": "ورود با کد پیامکی",
            "s": "#sms-tab",
            "f": -1,
        }
    ]

    async def visible(_page, _site):
        return items

    async def no_captcha(_page):
        return False

    class NeverCallLLM:
        async def complete(self, *_args, **_kwargs):
            raise AssertionError("login discovery must never call an LLM")

    class Page:
        url = "https://market.example/login"

    monkeypatch.setattr(heuristics, "_visible_items", visible)
    monkeypatch.setattr(login_learner, "has_captcha", no_captcha)

    catalog = asyncio.run(heuristics.discover_login_methods(Page(), NeverCallLLM(), "market"))

    assert catalog is not None
    assert catalog.recommended_method_id == "password"
    assert [item.id for item in catalog.methods] == ["password", "sms"]
    assert catalog.methods[0].trigger_selector == ""
    assert catalog.methods[1].trigger_selector == "#sms-tab"


def test_selected_method_is_converted_to_a_valid_ephemeral_login_path(monkeypatch):
    async def visible(_page, _site):
        return _password_form()

    async def no_captcha(_page):
        return False

    class Page:
        url = "https://market.example/login"

    class NeverCallLLM:
        async def complete(self, *_args, **_kwargs):
            raise AssertionError("selected-method discovery must never call an LLM")

    monkeypatch.setattr(heuristics, "_visible_items", visible)
    monkeypatch.setattr(login_learner, "has_captcha", no_captcha)
    method = LoginMethodSummary(id="password", label="ورود با رمز عبور")

    outcome = asyncio.run(heuristics.describe_selected_login_method(Page(), NeverCallLLM(), "market", method))

    assert outcome.path is not None
    assert outcome.path.active_method_id == "password"
    assert [item.kind for item in outcome.path.phases[0].inputs] == ["identifier", "password"]


def test_next_phase_is_detected_from_live_dom_without_model(monkeypatch):
    items = [
        {
            "t": "input",
            "type": "text",
            "name": "code",
            "autocomplete": "one-time-code",
            "s": "#code",
            "f": 0,
        },
        {"t": "button", "type": "submit", "x": "تأیید", "s": "#confirm", "f": 0},
    ]

    async def visible(_page, _site):
        return items

    class Page:
        url = "https://market.example/verify"

    class NeverCallLLM:
        async def complete(self, *_args, **_kwargs):
            raise AssertionError("next-phase discovery must never call an LLM")

    monkeypatch.setattr(heuristics, "_visible_items", visible)

    phase, more, reason = asyncio.run(heuristics.describe_next_phase(Page(), NeverCallLLM(), site="market"))

    assert reason == "ok"
    assert more is False
    assert phase is not None
    assert phase.inputs[0].kind == "otp"
    assert phase.submit_selector == "#confirm"


def test_detects_password_only_followup_phase():
    items = [
        {"t": "input", "type": "password", "name": "password", "s": "#password", "f": 1},
        {"t": "button", "type": "submit", "x": "ورود", "s": "#submit", "f": 1},
    ]

    candidates = heuristics._phase_candidates(items)

    assert len(candidates) == 1
    phase, method_id, _, _ = candidates[0]
    assert method_id == "password"
    assert [item.kind for item in phase.inputs] == ["password"]
    assert phase.submit_selector == "#submit"


def test_identifies_phone_first_login_as_sms():
    items = [
        {
            "t": "input",
            "type": "tel",
            "name": "phone",
            "placeholder": "شماره موبایل",
            "s": "#phone",
            "f": 0,
        },
        {"t": "button", "type": "submit", "x": "دریافت کد", "s": "#send", "f": 0},
    ]

    candidates = heuristics._phase_candidates(items)

    assert len(candidates) == 1
    phase, method_id, _field_text, _button_text = candidates[0]
    assert method_id == "sms"
    assert [item.kind for item in phase.inputs] == ["identifier"]


def test_short_otp_values_are_blocked_in_query_urls_without_substring_false_positives():
    from bidpilot.sitepath.login_runner import LoginSession

    session = LoginSession(site="test", base_url="https://market.example")
    session._secrets = ["1234", "ab"]

    assert session._leaks_secret("https://market.example/login?code=1234")
    assert session._leaks_secret("https://market.example/login?password=ab")
    session._secrets = ["pa+ss"]
    assert session._leaks_secret("https://market.example/login?password=pa%2Bss")
    assert not session._leaks_secret("https://market.example/static/labels.css?version=12345")
    assert not session._leaks_secret("https://market.example/search?query=about")



def test_auth_diagnostics_ignore_parscoders_background_notifications():
    from bidpilot.sitepath.login_runner import _is_auth_diagnostic_url

    assert not _is_auth_diagnostic_url("https://parscoders.com/notification/get-notification-data")
    assert _is_auth_diagnostic_url("https://parscoders.com/login")
    assert _is_auth_diagnostic_url("https://api.ponisha.ir/api/v1/auth/login")
