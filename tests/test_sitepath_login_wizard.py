import asyncio

from bidpilot.sitepath.login_runner import LoginOutcome
from bidpilot.sitepath.login_schema import LoginInput, LoginMethodOption
from bidpilot.sitepath.login_wizard import LoginWizard

ID = LoginInput(kind="identifier", label="شماره موبایل", selector="#a", hint="09123456789")
PW = LoginInput(kind="password", label="رمز عبور", selector="#b")
OTP = LoginInput(kind="otp", label="کد پیامکی", selector="#c")


class FakeSession:
    def __init__(self, script):
        self.script, self.submitted, self.closed = list(script), [], False
        self.expired = False
        self.deadline_refreshes = 0

    def touch_deadline(self):
        self.deadline_refreshes += 1

    async def open(self):
        return self.script.pop(0)

    async def submit(self, values):
        self.submitted.append(values)
        return self.script.pop(0)

    def select_method(self, method_id):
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

    def record(self, site, version, session, outcome, **kwargs):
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


def test_method_catalog_sends_clickable_inline_buttons_including_cookie_session():
    from types import SimpleNamespace

    method = LoginMethodOption(
        id="password",
        label="ورود با رمز عبور",
        description="نام کاربری و رمز عبور",
        phases=[{"inputs": [ID, PW], "submit_selector": "#go"}],
    )
    sent, keyboards = [], []

    async def send(text):
        sent.append(text)

    async def send_options(text, markup):
        sent.append(text)
        keyboards.append(markup)

    async def delete(_mid):
        return None

    session = FakeSession([LoginOutcome("choose_method", options=[method])])
    session.catalog_mode = True
    session.catalog = SimpleNamespace(
        recommended_method_id="password",
        recommendation_reason="روش مستقیم سایت",
    )

    class CatalogManager(FakeManager):
        def state(self, _site):
            return {"login_state": "ready"}

        def method_state(self, _site, _method_id):
            return "unlearned"

        def stored_method(self, _site, _method_id):
            return None

    wizard = LoginWizard(
        site="s",
        label="سایت",
        base_url="https://x.test",
        login_url="https://x.test/login",
        manager=CatalogManager(session),
        send=send,
        delete_message=delete,
        send_options=send_options,
    )

    assert run(wizard.start()) is None
    assert len(keyboards) == 1
    buttons = keyboards[0]["inline_keyboard"]
    callback_data = [row[0]["callback_data"] for row in buttons]
    assert "login-method:password" in callback_data
    assert "login-method:cookie_session" in callback_data
    assert "عدد" not in sent[-1]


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
        assert await wiz.on_text("0912", 10) is None and deleted == [10]  # identifier is private too
        assert await wiz.on_text("bad", 11) is None and deleted == [10, 11]  # password is wiped
        assert "اطلاعات ورود را نپذیرفت" in " ".join(sent)
        assert "رمز اشتباه است" not in " ".join(sent)
        await wiz.on_text("0912", 12)
        res = await wiz.on_text("good", 13)
        return res

    res = run(go())
    assert res.status == "ok" and res.cookie_header == "sess=1" and session.closed
    assert session.submitted == [["0912", "bad"], ["0912", "good"]]
    assert deleted == [10, 11, 12, 13]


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

    assert run(go()).status == "ok" and deleted == [1, 2]


def test_user_can_choose_between_ai_detected_site_login_methods():
    password_method = LoginMethodOption(
        id="password",
        label="ورود با رمز عبور",
        description="نام کاربری و رمز عبور",
        phases=[{"inputs": [ID, PW], "submit_selector": "#go"}],
        logged_in_markers=["خروج از حساب"],
    )
    sms_method = LoginMethodOption(
        id="sms",
        label="ورود با کد پیامکی",
        description="شماره موبایل و سپس کد یک‌بارمصرف",
        phases=[{"inputs": [ID], "submit_selector": "#send"}],
        expects_more=True,
    )
    wiz, session, sent, _ = make(
        [
            LoginOutcome("choose_method", options=[password_method, sms_method]),
            LoginOutcome("need_input", inputs=[ID], user_note="شماره موبایل را وارد کن"),
            LoginOutcome("need_input", inputs=[OTP]),
            LoginOutcome("ok", cookie_header="sess=chosen"),
        ]
    )

    async def go():
        assert await wiz.start() is None
        assert "ورود با رمز عبور" in sent[-1] and "ورود با کد پیامکی" in sent[-1]
        assert await wiz.on_text("2") is None
        assert "روش" in " ".join(sent)
        # The selected method determines the next site-specific fields.
        assert "شماره موبایل" in sent[-1]
        await wiz.on_text("0912", 21)
        assert "کد پیامکی" in sent[-1]
        return await wiz.on_text("1234", 22)

    result = run(go())
    assert result.status == "ok"
    assert session.closed


def test_stale_shared_route_sends_hourglass_and_reanalyzes_before_requesting_secrets():
    from bidpilot.sitepath.login_schema import parse_login_path

    old_path = parse_login_path(
        {
            "login_path": "/login",
            "phases": [
                {
                    "inputs": [{"kind": "identifier", "label": "ایمیل", "selector": "#old"}],
                    "submit_selector": "#go",
                }
            ],
        },
        site="s",
    )
    first = FakeSession([LoginOutcome("structural", message="selector missing", path=old_path)])
    second = FakeSession([LoginOutcome("need_input", inputs=[ID])])

    class Manager:
        def __init__(self):
            self.status = "ready"
            self.owner = ""
            self.sessions = [first, second]
            self.recorded = []

        def state(self, site):
            return {"login_state": self.status, "relogin_owner": self.owner}

        def pending(self, site):
            return None

        def stored(self, site):
            return (1, old_path)

        def new_session(self, **_kwargs):
            return self.sessions.pop(0), 1 if self.status == "ready" else None

        def record(self, site, version, session, outcome, **_kwargs):
            self.recorded.append(outcome.status)

        def mark_relearning(self, site, *, owner_id, reason):
            self.status, self.owner = "relearning", str(owner_id)
            return True

        def save_pending(self, site, path, *, owner_id):
            return 2

    sent, stickers = [], []

    async def send(message):
        sent.append(message)

    async def delete(_message_id):
        return None

    async def hourglass():
        stickers.append("sent")

    wizard = LoginWizard(
        site="s",
        label="سایت",
        base_url="https://x.test",
        login_url="https://x.test/login",
        manager=Manager(),
        send=send,
        delete_message=delete,
        send_hourglass=hourglass,
        requester_id="777",
    )
    result = asyncio.run(wizard.start())
    assert result is None
    assert stickers == ["sent"]
    assert "ورود خودکار" in " ".join(sent)
    assert "selector missing" not in " ".join(sent)
    assert "شماره موبایل" in sent[-1]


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
    assert res2.status == "fallback" and res2.reason == "captcha" and s2.closed
    assert not any("captcha" in item.lower() or "Error" in item for item in sent2)


def test_unpredicted_next_phase_is_detected_from_live_dom_without_probe(monkeypatch):
    from bidpilot.sitepath import login_runner
    from bidpilot.sitepath.login_runner import LoginSession
    from bidpilot.sitepath.login_schema import LoginPhase, parse_login_path

    path = parse_login_path(
        {
            "login_path": "/login",
            "expects_more": False,
            "phases": [
                {
                    "inputs": [{"kind": "identifier", "label": "ایمیل", "selector": "#email"}],
                    "submit_selector": "#continue",
                }
            ],
        },
        site="s",
    )
    next_phase = LoginPhase(
        inputs=[{"kind": "otp", "label": "کد پیامکی", "selector": "#otp"}],
        submit_selector="#verify",
    )
    session = LoginSession(
        site="s",
        base_url="https://x.test",
        path=path,
        llm=object(),
    )
    session._page = object()
    calls = []

    async def describe_next_phase(_page, _llm, *, site):
        calls.append(site)
        return next_phase, False, "ok"

    async def safety_check(_phase):
        return "", ""

    monkeypatch.setattr(login_runner.ll, "describe_next_phase", describe_next_phase)
    monkeypatch.setattr(session, "_phase_safety_check", safety_check)

    result = asyncio.run(session._next_screen(elapsed=2.0))

    assert result.status == "need_input"
    assert result.inputs[0].kind == "otp"
    assert session.phase == 1
    assert len(session.path.phases) == 2
    assert session.path.expects_more is False
    assert calls == ["s"]


def test_adaptive_login_does_not_claim_a_global_route_learning_lease():
    sent = []
    session = FakeSession([LoginOutcome("need_input", inputs=[ID])])

    class Manager(FakeManager):
        def __init__(self):
            super().__init__(session)
            self.status = "manual_only"
            self.claims = []
            self.session_kwargs = None

        def state(self, site):
            return {
                "login_state": "relearning" if self.claims else self.status,
                "relogin_owner": "777" if self.claims else "",
            }

        def pending(self, site):
            return None

        def mark_relearning(self, site, *, owner_id, reason):
            self.claims.append((site, owner_id, reason))
            return True

        def new_session(self, **kwargs):
            self.session_kwargs = kwargs
            return self.session, None

    manager = Manager()

    async def send(text):
        sent.append(text)

    async def delete(_mid):
        return None

    wizard = LoginWizard(
        site="ponisha",
        label="پونیشا",
        base_url="https://ponisha.ir",
        login_url="https://ponisha.ir/users/login",
        manager=manager,
        send=send,
        delete_message=delete,
        requester_id="777",
    )

    async def go():
        assert await wizard.start() is None
        await wizard.cancel()

    run(go())
    assert manager.claims == []
    assert manager.session_kwargs["catalog_mode"] is True
    assert manager.session_kwargs["llm"] is None
    assert manager.session_kwargs["force_learn"] is False
    assert session.closed



def test_expired_login_input_is_deleted_and_never_submitted():
    wiz, session, sent, deleted = make([LoginOutcome("need_input", inputs=[PW])])

    async def go():
        assert await wiz.start() is None
        session.expired = True
        return await wiz.on_text("do-not-log-this-secret", 99)

    result = run(go())

    assert result.status == "fallback"
    assert result.reason == "transient"
    assert deleted == [99]
    assert session.submitted == []
    assert session.closed
    assert any("مهلت ورود تمام شده" in message for message in sent)


def test_user_input_refreshes_interactive_session_deadline():
    wiz, session, _sent, deleted = make(
        [
            LoginOutcome("need_input", inputs=[ID, PW]),
            LoginOutcome("need_input", inputs=[OTP]),
        ]
    )

    async def go():
        assert await wiz.start() is None
        await wiz.on_text("09120000000", 101)
        return session.deadline_refreshes

    refreshes = run(go())

    assert refreshes == 1
    assert deleted == [101]
