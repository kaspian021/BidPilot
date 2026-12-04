import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

import pytest

pytest.importorskip("playwright")

from bidpilot.sitepath.login_runner import LoginSession
from bidpilot.sitepath.login_schema import parse_login_path
from bidpilot.sitepath.schema import PlaybookError

LOGIN_HTML = """<html><body><h1>ورود</h1>{notice}
<form method="post" action="/login"><input id="u" name="u" placeholder="نام کاربری"><input id="p" name="p" type="password">
<button id="go" type="submit">ورود</button></form></body></html>"""
OTP_PHONE = """<html><body><h1>ورود</h1>{notice}<form method="post" action="/login"><input id="phone" name="phone">
<button id="send" type="submit">دریافت کد</button></form></body></html>"""
OTP_CODE = """<html><body><h1>کد تایید</h1>{notice}<form method="post" action="/verify"><input id="code" name="code">
<button id="verify" type="submit">تایید</button></form></body></html>"""
CAPTCHA = "<html><body><form><input id='u'><div class='g-recaptcha' style='width:80px;height:40px'></div></form></body></html>"
DASH = "<html><body><a>خروج از حساب</a></body></html>"


def serve(kind):
    class H(BaseHTTPRequestHandler):
        def _send(self, body, code=200, extra=None):
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self):
            if self.path.startswith("/dashboard"):
                return (
                    self._send(DASH)
                    if "sess=ok" in (self.headers.get("Cookie") or "")
                    else self._send("", 302, {"Location": "/login"})
                )
            page = {"password": LOGIN_HTML, "otp": OTP_PHONE, "captcha": CAPTCHA}[kind]
            self._send(page.format(notice="") if "{notice}" in page else page)

        def do_POST(self):
            data = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
            ok = {
                "/login": lambda: (
                    data.get("u") == ["09121234567"] and data.get("p") == ["secret"]
                    if kind == "password"
                    else data.get("phone") == ["09121234567"]
                ),
                "/verify": lambda: data.get("code") == ["1234"],
            }[self.path]()
            if self.path == "/login" and kind == "otp":
                return (
                    self._send(OTP_CODE.format(notice=""))
                    if ok
                    else self._send(OTP_PHONE.format(notice="<div class='alert'>شماره نامعتبر است</div>"))
                )
            if ok:
                return self._send("", 302, {"Location": "/dashboard", "Set-Cookie": "sess=ok; Path=/"})
            page = LOGIN_HTML if kind == "password" else OTP_CODE
            self._send(page.format(notice="<div class='alert'>رمز عبور یا کد اشتباه است</div>"))

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


class LLM:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), 0

    async def complete(self, system, user, **kw):
        self.calls += 1

        class R:
            text = self.answers.pop(0)

        return R()


PASSWORD_ANSWER = json.dumps(
    {
        "login_path": "/login",
        "phases": [
            {
                "inputs": [
                    {"kind": "identifier", "label": "نام کاربری", "selector": "#u"},
                    {"kind": "password", "label": "رمز عبور", "selector": "#p"},
                ],
                "submit_selector": "#go",
            }
        ],
        "logged_in_markers": ["خروج از حساب"],
        "user_note": "با نام کاربری و رمز وارد می‌شویم.",
    }
)
OTP_ANSWER = json.dumps(
    {
        "login_path": "/login",
        "expects_more": True,
        "phases": [
            {
                "inputs": [{"kind": "identifier", "label": "شماره موبایل", "selector": "#phone"}],
                "submit_selector": "#send",
            }
        ],
        "logged_in_markers": ["خروج از حساب"],
        "user_note": "کد تأیید پیامک می‌شود.",
    }
)
OTP_NEXT = json.dumps(
    {
        "phase": {
            "inputs": [{"kind": "otp", "label": "کد پیامکی", "selector": "#code"}],
            "submit_selector": "#verify",
        },
        "expects_more": False,
    }
)



MULTI_METHOD_ANSWER = json.dumps(
    {
        "login_path": "/login",
        "methods": [
            {
                "id": "password",
                "label": "ورود با رمز عبور",
                "description": "نام کاربری و رمز عبور",
                "phases": [
                    {
                        "inputs": [
                            {"kind": "identifier", "label": "نام کاربری", "selector": "#u"},
                            {"kind": "password", "label": "رمز عبور", "selector": "#p"},
                        ],
                        "submit_selector": "#go",
                    }
                ],
                "logged_in_markers": ["خروج از حساب"],
                "user_note": "نام کاربری و رمز عبور را وارد کن.",
            },
            {
                "id": "sms",
                "label": "ورود با کد پیامکی",
                "description": "شماره موبایل و کد یک‌بارمصرف",
                "phases": [
                    {
                        "inputs": [
                            {"kind": "identifier", "label": "شماره موبایل", "selector": "#u"},
                            {"kind": "otp", "label": "کد پیامکی", "selector": "#p"},
                        ],
                        "submit_selector": "#go",
                    }
                ],
                "expects_more": False,
                "logged_in_markers": ["خروج از حساب"],
                "user_note": "کد یک‌بارمصرف را وارد کن.",
            },
        ],
        "phases": [
            {
                "inputs": [
                    {"kind": "identifier", "label": "نام کاربری", "selector": "#u"},
                    {"kind": "password", "label": "رمز عبور", "selector": "#p"},
                ],
                "submit_selector": "#go",
            }
        ],
        "logged_in_markers": ["خروج از حساب"],
    }
)


def run(coro):
    return asyncio.run(coro)


def test_schema_rejects_unsafe_and_incomplete():
    base = json.loads(PASSWORD_ANSWER)
    for bad in (
        {**base, "login_path": "https://evil.example/login"},
        {
            **base,
            "phases": [
                {"inputs": [{"kind": "password", "label": "رمز", "selector": "#p"}], "submit_selector": "#go"}
            ],
        },
        {
            **base,
            "phases": [
                {
                    "inputs": [{"kind": "identifier", "label": "x<y>", "selector": "#u"}],
                    "submit_selector": "#go",
                }
            ],
        },
        {
            **base,
            "phases": [
                {
                    "inputs": [{"kind": "identifier", "label": "نام", "selector": "a{b}"}],
                    "submit_selector": "#go",
                }
            ],
        },
    ):
        with pytest.raises(PlaybookError):
            parse_login_path(bad, site="s")
    assert parse_login_path(base, site="s").method == "password"


def test_learn_password_login_then_reuse_without_llm():
    srv, base = serve("password")

    async def go():
        s = LoginSession(site="fake", base_url=base, login_url=base + "/login", llm=LLM(PASSWORD_ANSWER))
        first = await s.open()
        assert first.status == "need_input" and [i.kind for i in first.inputs] == ["identifier", "password"]
        assert first.inputs[1].secret and first.user_note
        bad = await s.submit(["09121234567", "wrong"])
        assert bad.status == "bad_login" and "اشتباه" in bad.message
        ok = await s.submit(["09121234567", "secret"])
        await s.close()
        assert ok.status == "ok" and "sess=ok" in ok.cookie_header
        # second user: stored path, no LLM at all
        llm = LLM()
        s2 = LoginSession(site="fake", base_url=base, path=ok.path, llm=llm)
        assert (await s2.open()).status == "need_input"
        done = await s2.submit(["09121234567", "secret"])
        await s2.close()
        assert done.status == "ok" and llm.calls == 0

    try:
        run(go())
    finally:
        srv.shutdown()


def test_two_step_sms_login_is_completed_live():
    srv, base = serve("otp")

    async def go():
        s = LoginSession(site="fake", base_url=base, login_url=base + "/login", llm=LLM(OTP_ANSWER, OTP_NEXT))
        first = await s.open()
        assert first.inputs[0].label == "شماره موبایل"
        second = await s.submit(["09121234567"])
        assert second.status == "need_input" and second.inputs[0].kind == "otp" and second.inputs[0].secret
        wrong = await s.submit(["0000"])
        assert wrong.status == "bad_login"
        # a wrong code keeps the same screen: retry with the right one
        ok = await s.submit(["1234"])
        await s.close()
        assert ok.status == "ok" and len(ok.path.phases) == 2 and not ok.path.expects_more
        assert parse_login_path(ok.path.model_dump(), site="fake").method == "otp"

    try:
        run(go())
    finally:
        srv.shutdown()



def test_ai_discovery_offers_multiple_login_methods_and_saves_the_used_one():
    srv, base = serve("password")

    async def go():
        s = LoginSession(
            site="fake",
            base_url=base,
            login_url=base + "/login",
            llm=LLM(MULTI_METHOD_ANSWER),
        )
        choice = await s.open()
        assert choice.status == "choose_method"
        assert [item.id for item in choice.options] == ["password", "sms"]

        password = s.select_method("password")
        assert password.status == "need_input"
        assert [item.kind for item in password.inputs] == ["identifier", "password"]
        ok = await s.submit(["09121234567", "secret"])
        await s.close()
        assert ok.status == "ok"
        assert ok.path.active_method_id == "password"
        assert len(ok.path.methods) == 2
        # The selected method includes its validated route; alternatives remain available.
        saved = next(item for item in ok.path.methods if item.id == "password")
        assert len(saved.phases) == 1 and saved.phases[0].inputs[1].kind == "password"

    try:
        run(go())
    finally:
        srv.shutdown()



def test_login_form_safety_rejects_get_external_action_and_unbound_inputs():
    from bidpilot.sitepath.login_schema import LoginPhase

    class Locator:
        def __init__(self, details):
            self.details = details
            self.first = self

        async def evaluate(self, _script, _selectors):
            return self.details

    class Page:
        def __init__(self, details):
            self.details = details

        def locator(self, _selector):
            return Locator(self.details)

    phase = LoginPhase(
        inputs=[
            {"kind": "identifier", "label": "ایمیل", "selector": "#email"},
            {"kind": "password", "label": "رمز عبور", "selector": "#password"},
        ],
        submit_selector="#submit",
    )

    async def go():
        session = LoginSession(site="fake", base_url="https://fake.test", path=None)
        session._page = Page(
            {
                "action": "https://fake.test/login",
                "method": "post",
                "target": "_self",
                "inputsSameForm": True,
            }
        )
        assert await session._phase_safety_error(phase) == ""

        session._page = Page(
            {
                "action": "https://identity-provider.test/collect",
                "method": "post",
                "target": "_self",
                "inputsSameForm": True,
            }
        )
        assert "دامنه" in await session._phase_safety_error(phase)

        session._page = Page(
            {
                "action": "https://fake.test/login",
                "method": "get",
                "target": "_self",
                "inputsSameForm": True,
            }
        )
        assert "POST" in await session._phase_safety_error(phase)

        session._page = Page(
            {
                "action": "https://fake.test/login",
                "method": "post",
                "target": "_self",
                "inputsSameForm": False,
            }
        )
        assert "متعلق به یک فرم" in await session._phase_safety_error(phase)

    run(go())


def test_login_success_requires_real_authenticated_page_evidence():
    from bidpilot.sitepath.login_runner import _cookie_matches

    path = parse_login_path(
        {
            "login_path": "/login",
            "phases": [
                {
                    "inputs": [{"kind": "identifier", "label": "ایمیل", "selector": "#email"}],
                    "submit_selector": "#submit",
                }
            ],
            "logged_in_markers": ["متن ساختگی که در صفحه نیست"],
        },
        site="fake",
    )

    class Locator:
        @property
        def first(self):
            return self

        async def is_visible(self):
            return False

    class Context:
        def __init__(self, cookies):
            self._cookies = cookies

        async def cookies(self):
            return self._cookies

    class Page:
        url = "https://fake.test/dashboard"

        def __init__(self, text, cookies=()):
            self._text = text
            self.context = Context(list(cookies))

        def locator(self, selector):
            return Locator()

        async def evaluate(self, *_args):
            return self._text

    async def go():
        session = LoginSession(site="fake", base_url="https://fake.test", path=path)
        session._page = Page("به صفحه اصلی خوش آمدید")
        assert not await session._logged_in(5.0)
        session._page = Page("خروج از حساب")
        assert await session._logged_in(5.0)
        session._page = Page(
            "به پنل کاربری خوش آمدید",
            [{"name": "sessionid", "domain": "fake.test", "path": "/"}],
        )
        assert await session._logged_in(5.0)

    async def _async_cookies(value):
        return value

    async def _async_text(value):
        return value

    run(go())
    assert _cookie_matches(".fake.test", "www.fake.test")
    assert not _cookie_matches("sub.fake.test", "fake.test")



def test_same_site_requires_https_origin_or_loopback_test_server():
    from bidpilot.sitepath.login_runner import same_site

    assert same_site("https://www.fake.test/login", "https://fake.test")
    assert not same_site("https://fake.test:444/login", "https://fake.test")
    assert not same_site("http://fake.test/login", "https://fake.test")
    assert same_site("http://127.0.0.1:8123/login", "http://127.0.0.1:8123")


def test_captcha_page_is_reported_not_attempted():
    srv, base = serve("captcha")

    async def go():
        llm = LLM()
        s = LoginSession(site="fake", base_url=base, login_url=base + "/login", llm=llm)
        out = await s.open()
        await s.close()
        assert out.status == "captcha" and llm.calls == 0

    try:
        run(go())
    finally:
        srv.shutdown()
