from datetime import datetime, timezone

from bidpilot.error_analyzer import analyze_error, analyze_with_llm
from bidpilot.models import SubmissionResult, SubmissionStatus
from bidpilot.pipeline import BidPipeline
from bidpilot.scheduler import Scheduler, seconds_until_daily_reset
from bidpilot.settings_store import SettingsStore
from bidpilot.sources import html_parser

NOTICE = "تعداد 1 پیشنهاد روزانه شما به پایان رسیده است. لطفا عضویت خود را ارتقاء دهید و یا بعدا اقدام به ثبت پیشنهاد کنید."


def test_sites_real_daily_quota_sentence_is_a_daily_limit_not_a_menu_false_positive():
    page = f"<nav>خرید اشتراک ارتقاء حساب</nav><div class='alert'>{NOTICE}</div>"
    snippet, daily = html_parser.strict_limit_notice(page)
    assert snippet and daily
    assert html_parser.is_daily_limit_error(page)
    assert html_parser.strict_limit_notice("<nav>خرید اشتراک ارتقاء حساب</nav>") == ("", False)
    assert analyze_error(NOTICE)["category"] == "daily_limit"


def test_reset_is_computed_in_tehran_time():
    # 20:00 UTC = 23:30 Tehran -> 40 minutes to 00:10
    now = datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc)
    assert seconds_until_daily_reset(now) == 40 * 60


async def test_daily_limit_pauses_the_source_until_the_reset_instead_of_stopping(tmp_path):
    class Report:
        source = "parscoders"
        subscription_required = True
        daily_limit = True
        errors = ["quota"]

        def summary(self):
            return "daily"

    class App:
        def __init__(self):
            from types import SimpleNamespace

            self.config = SimpleNamespace(
                runtime=SimpleNamespace(poll_interval_seconds=600, jitter_seconds=0, live=True)
            )
            self.sources = {"parscoders": object()}
            self.cycles = 0
            self.notifiers = None

        async def cycle(self, sources=None):
            self.cycles += 1
            return [Report()]

    app = App()
    scheduler = Scheduler(app, interval=600, jitter=0, store=SettingsStore(tmp_path / "s.json"))
    scheduler._park_failed_sources(await app.cycle())
    assert "parscoders" not in scheduler._blocked  # not parked forever
    assert scheduler._paused_until["parscoders"] > 0
    assert scheduler._active_sources() == []


def test_three_identical_site_failures_in_a_row_count_as_systemic():
    def plan(msg, status=SubmissionStatus.FAILED):
        return type("P", (), {"result": SubmissionResult(status=status, message=msg)})()

    streak = ("", 0)
    for _ in range(3):
        streak = BidPipeline._systemic_streak(
            plan("دکمهٔ «ارسال پیشنهاد» بعد از پر شدن فرم دیده نشد"), *streak
        )
    assert streak == ("submit_button_missing", 3)
    assert BidPipeline._systemic_streak(plan("ok", SubmissionStatus.SUBMITTED), *streak) == ("", 0)
    assert BidPipeline._systemic_streak(plan("خطای عجیب"), *streak) == ("", 0)


async def test_ai_diagnosis_gets_the_page_snapshot_and_no_secrets():
    seen = {}

    class FakeLLM:
        async def complete(self, system, prompt, max_tokens=0):
            seen["prompt"] = prompt
            return type(
                "R", (), {"text": '{"title": "سقف روزانه پر شده", "action": "فردا", "retry": "later"}'}
            )()

    out = await analyze_with_llm(
        "دکمه پیدا نشد",
        FakeLLM(),
        context={
            "path": "/project/1",
            "title": "t",
            "notices": ["پیام سایت"],
            "text_head": "متن صفحه password=hunter2xx",
        },
    )
    assert out["title"] == "سقف روزانه پر شده" and out["retry"] == "later"
    assert "پیام سایت" in seen["prompt"] and "hunter2xx" not in seen["prompt"]


async def test_a_paid_for_proposal_is_reused_after_a_transient_site_failure():
    from types import SimpleNamespace

    from bidpilot.models import Budget, Project
    from bidpilot.pipeline import RunReport

    calls = {"generate": 0, "submit": 0}

    class Gen:
        last_llm_error = ""

        async def generate(self, project, amount, delivery):
            calls["generate"] += 1
            from bidpilot.models import Proposal

            return Proposal(text="متن پیشنهاد")

    class Src:
        async def submit_bid(self, project, proposal, amount, delivery):
            calls["submit"] += 1
            if calls["submit"] == 1:
                return SubmissionResult(
                    status=SubmissionStatus.FAILED,
                    message="فرم پیشنهاد بعد از 3 بار کلیک باز نشد",
                    payload_debug={"transient": True},
                )
            return SubmissionResult(status=SubmissionStatus.SUBMITTED, message="ok")

    class Notifiers:
        async def dispatch(self, event):
            return None

    pipe = BidPipeline.__new__(BidPipeline)
    pipe.generator, pipe.live, pipe.sources, pipe.notifiers = Gen(), True, {"s": Src()}, Notifiers()
    pipe.user_chat_id = ""
    project = Project(
        source="s", external_id="1", title="t", description="d", url="http://x/1", budget=Budget(min=1, max=2)
    )
    pricing = SimpleNamespace(rationale="r")

    first = await pipe._propose_and_submit(project, RunReport(source="s"), pricing, 100, 5)
    assert first.result.status == SubmissionStatus.FAILED
    second = await pipe._propose_and_submit(project, RunReport(source="s"), pricing, 100, 5)
    assert second.result.status == SubmissionStatus.SUBMITTED
    assert calls == {"generate": 1, "submit": 2}  # the LLM was paid for once


def test_form_not_opened_is_classified_and_counts_as_systemic():
    from bidpilot.pipeline import _SYSTEMIC_CATEGORIES

    found = analyze_error("فرم پیشنهاد بعد از 3 بار کلیک روی «ارسال پیشنهاد» باز نشد")["category"]
    assert found == "form_not_opened" and found in _SYSTEMIC_CATEGORIES
