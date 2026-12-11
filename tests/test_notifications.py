from bidpilot.models import (
    BidPlan,
    Budget,
    Event,
    EventKind,
    Project,
    Proposal,
    SubmissionResult,
    SubmissionStatus,
)
from bidpilot.notifications.formatting import render_event, render_user_event
from bidpilot.notifications.telegram import TelegramNotifier, split_message


def make_event(kind=EventKind.BID_SUBMITTED) -> Event:
    project = Project(
        source="parscoders",
        external_id="42",
        title="ربات تلگرام <فروشگاهی>",
        url="https://parscoders.com/project/42",
        budget=Budget(min=500_000, max=1_500_000),
        skills=["Python"],
    )
    bid = BidPlan(
        project=project,
        amount=1_000_000,
        delivery_days=14,
        rationale="وسط بازه کارفرما",
        proposal=Proposal(text="سلام و وقت بخیر ..."),
        result=SubmissionResult(status=SubmissionStatus.SUBMITTED, message="ثبت شد"),
    )
    return Event(kind=kind, title=project.title, project=project, bid=bid)


def test_render_event_escapes_html_and_includes_key_fields():
    html = render_event(make_event())
    assert "&lt;فروشگاهی&gt;" in html
    assert "1 میلیون تومان" in html
    assert "ثبت شد" in html
    assert "متن پیشنهاد" in html


def test_render_event_without_proposal_body():
    event = make_event()
    html = render_event(event, full_proposal=False)
    assert "متن پیشنهاد" not in html
    assert "پیشنهاد ارسال شد" in html


def test_split_message_respects_limit():
    text = "\n".join(f"خط شماره {i} " + "x" * 100 for i in range(100))
    chunks = split_message(text, 500)
    assert len(chunks) > 1
    assert all(len(chunk) <= 500 for chunk in chunks)
    assert "".join(chunks).replace("\n", "") == text.replace("\n", "")


def test_notifier_disabled_without_token():
    assert TelegramNotifier(None, ["123"]).enabled is False
    assert TelegramNotifier("token", []).enabled is False
    assert TelegramNotifier("token", ["123"]).enabled is True



def test_user_event_is_compact_and_does_not_expose_full_proposal_by_default():
    event = make_event()
    text = render_user_event(event)

    assert "پیشنهاد با موفقیت ثبت شد" in text
    assert "مشاهده پروژه" in text
    assert "1 میلیون تومان" in text
    assert "سلام و وقت بخیر" not in text
    assert "منطق قیمت" not in text


def test_user_event_suppresses_skipped_project_noise_by_default():
    event = make_event(EventKind.BID_SKIPPED)
    assert render_user_event(event) == ""


def test_user_event_error_hides_raw_diagnostics_and_gives_next_step():
    event = Event(
        kind=EventKind.ERROR,
        title="خطا در منبع ponisha",
        body="ReadTimeout while requesting /dashboard; cookie=session-secret",
    )
    text = render_user_event(event)

    assert "در اجرای ربات مشکلی پیش آمد" in text
    assert "ReadTimeout" not in text
    assert "session-secret" not in text
    assert "جزئیات فنی" in text


def test_telegram_notifier_suppresses_skips_without_sending_http():
    class FakeClient:
        def __init__(self):
            self.calls = []

        async def post(self, url, json):
            self.calls.append((url, json))
            return type("Response", (), {"status_code": 200})()

    client = FakeClient()
    notifier = TelegramNotifier("token", ["123"], client=client)
    import asyncio

    assert asyncio.run(notifier.send(make_event(EventKind.BID_SKIPPED))) is True
    assert client.calls == []
