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
from bidpilot.notifications.formatting import render_event
from bidpilot.notifications.telegram import TelegramNotifier, _telegram_safe_event, split_message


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


def test_telegram_hides_internal_failures_and_sanitizes_account_guidance():
    system_event = make_event(EventKind.ERROR)
    system_event.bid.result.status = SubmissionStatus.FAILED
    system_event.bid.result.message = "Traceback: internal proxy URL and token=secret"

    assert _telegram_safe_event(system_event) is None

    account_event = make_event(EventKind.ERROR)
    account_event.bid.result.status = SubmissionStatus.FAILED
    account_event.bid.result.message = "not_logged_in: API bearer accepted, guest_header_pair"
    account_event.bid.result.payload_debug = {"reason_code": "not_logged_in", "api_token": "secret"}
    safe_event = _telegram_safe_event(account_event)

    assert safe_event is not None
    rendered = render_event(safe_event)
    assert "secret" not in rendered
    assert "guest_header_pair" not in rendered
    assert "Traceback" not in rendered
    assert "تو را مهمان دید" in rendered
    assert "not_logged_in" in account_event.bid.result.message


async def test_digest_keeps_account_guidance_and_suppresses_system_diagnostics():
    from types import SimpleNamespace

    from bidpilot.app import Application
    from bidpilot.pipeline import RunReport

    class FakeApplication:
        notifiers = object()
        config = SimpleNamespace(
            runtime=SimpleNamespace(notify_error_cooldown_seconds=0, notify_digest=False)
        )

        def __init__(self):
            self.events = []

        def _label(self, source):
            return source

        async def _send(self, event):
            self.events.append(event)

        def _first_time(self, *args):
            return True

    app = FakeApplication()
    auth_report = RunReport(
        source="ponisha",
        authentication_failed=True,
        errors=["Traceback: internal proxy error"],
    )
    await Application._dispatch_digest(app, [auth_report])

    assert len(app.events) == 1
    assert app.events[0].kind is EventKind.DIGEST
    assert "Traceback" not in app.events[0].body
    assert "/market" in app.events[0].body

    app.events.clear()
    system_report = RunReport(
        source="ponisha",
        systemic_failure="form_changed",
        systemic_detail="Traceback: internal selector details",
    )
    await Application._dispatch_digest(app, [system_report])
    assert app.events == []
