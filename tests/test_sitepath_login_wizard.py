import asyncio

from bidpilot.sitepath.login_runner import LoginOutcome
from bidpilot.sitepath.login_schema import LoginInput
from bidpilot.sitepath.login_wizard import LoginWizard

ID = LoginInput(kind="identifier", label="شماره موبایل", selector="#a", hint="09123456789")
PW = LoginInput(kind="password", label="رمز عبور", selector="#b")
OTP = LoginInput(kind="otp", label="کد پیامکی", selector="#c")


class FakeSession:
    def __init__(self, script):
        self.script, self.submitted, self.closed = list(script), [], False

    async def open(self):
        return self.script.pop(0)

    async def submit(self, values):
        self.submitted.append(values)
        return self.script.pop(0)

    async def close(self):
        self.closed = True


class FakeManager:
    def __init__(self, session, known=False):
        self.session, self.known, self.recorded = session, known, []

    def stored(self, site):
        return object() if self.known else None

    def new_session(self, **kw):
        return self.session, None

    def record(self, site, version, session, outcome):
        self.recorded.append(outcome.status)


def make(script, known=False):
    sent, deleted = [], []

    async def send(text):
        sent.append(text)

    async def delete(mid):
        deleted.append(mid)

    session = FakeSession(script)
    wiz = LoginWizard(
        site="s",
        label="سایت",
        base_url="https://x.test",
        login_url="https://x.test/login",
        manager=FakeManager(session, known),
        send=send,
        delete_message=delete,
    )
    return wiz, session, sent, deleted


def run(coro):
    return asyncio.run(coro)


def test_password_login_with_one_wrong_attempt_and_secret_deletion():
    wiz, session, sent, deleted = make(
        [
            LoginOutcome("need_input", inputs=[ID, PW], user_note="با رمز وارد می‌شویم"),
            LoginOutcome("bad_login", message="رمز اشتباه است"),
            LoginOutcome("ok", cookie_header="sess=1"),
        ]
    )

    async def go():
        assert await wiz.start() is None
        assert "شماره موبایل" in sent[-1]
        assert await wiz.on_text("0912", 10) is None and deleted == []  # identifier is not secret
        assert await wiz.on_text("bad", 11) is None and deleted == [11]  # password is wiped from the chat
        assert "رمز اشتباه" in " ".join(sent)
        await wiz.on_text("0912", 12)
        res = await wiz.on_text("good", 13)
        return res

    res = run(go())
    assert res.status == "ok" and res.cookie_header == "sess=1" and session.closed
    assert session.submitted == [["0912", "bad"], ["0912", "good"]]
    assert deleted == [11, 13]


def test_sms_two_step_flow_asks_for_the_code_second():
    wiz, session, sent, deleted = make(
        [
            LoginOutcome("need_input", inputs=[ID], user_note="کد پیامک می‌شود"),
            LoginOutcome("need_input", inputs=[OTP]),
            LoginOutcome("ok", cookie_header="sess=2"),
        ]
    )

    async def go():
        await wiz.start()
        await wiz.on_text("0912", 1)
        assert "کد پیامکی" in sent[-1] and "پاک" in sent[-1]
        return await wiz.on_text("1234", 2)

    assert run(go()).status == "ok" and deleted == [2]


def test_three_failures_and_captcha_fall_back_to_cookie():
    wiz, *_ = make([LoginOutcome("need_input", inputs=[PW])] + [LoginOutcome("bad_login", message="x")] * 3)

    async def go():
        await wiz.start()
        res = None
        for i in range(3):
            res = await wiz.on_text("p", i)
        return res

    assert run(go()).status == "fallback"
    wiz2, s2, sent2, _ = make([LoginOutcome("captcha", message="c")])
    res2 = run(wiz2.start())
    assert res2.status == "fallback" and res2.reason == "captcha" and "کپچا" in sent2[-1] and s2.closed
