"""Event -> human-readable message (Telegram HTML flavour, reused by console/webhook)."""

from __future__ import annotations

from html import escape

from ..error_analyzer import analyze_error
from ..models import BidPlan, Event, EventKind, Project, SubmissionStatus
from ..pricing.budget import format_toman
from ..text import to_persian_digits, truncate

_STATUS_FA = {
    SubmissionStatus.SUBMITTED.value: "✅ پیشنهاد ثبت شد",
    SubmissionStatus.DRY_RUN.value: "🧪 آزمایشی (بدون ارسال)",
    SubmissionStatus.FAILED.value: "❌ ارسال ناموفق",
    SubmissionStatus.SKIPPED.value: "⏭ رد شد",
}


def _e(text: str | None) -> str:
    return escape(text or "", quote=False)


def _project_block(project: Project) -> str:
    budget = project.budget.as_text() if project.budget else "اعلام نشده"
    lines = [
        f"<b>{_e(project.title)}</b>",
        f"💰 بودجه کارفرما: {_e(budget)}",
    ]
    if project.skills:
        lines.append(f"🧩 مهارت‌ها: {_e('، '.join(project.skills[:6]))}")
    if project.category:
        lines.append(f"📂 دسته: {_e(project.category)}")
    if project.url:
        lines.append(f"🔗 {_e(project.url)}")
    return "\n".join(lines)


def _bid_block(bid: BidPlan) -> str:
    status = bid.result.status.value if bid.result else SubmissionStatus.SKIPPED.value
    lines = [
        f"<b>{_STATUS_FA.get(status, status)}</b>",
        f"💵 قیمت پیشنهادی: {_e(format_toman(bid.amount))}",
    ]
    if bid.delivery_days:
        lines.append(f"⏱ تحویل: {to_persian_digits(str(bid.delivery_days))} روز")
    if bid.rationale:
        lines.append(f"📐 منطق قیمت: {_e(bid.rationale)}")
    if bid.result and bid.result.message:
        lines.append(f"📝 نتیجه سایت: {_e(bid.result.message)}")
        if status == SubmissionStatus.FAILED.value:
            ai = (bid.result.payload_debug or {}).get("analysis")
            analysis = (
                ai
                if isinstance(ai, dict) and ai.get("title")
                else analyze_error(bid.result.message, status_code=bid.result.http_status)
            )
            if analysis.get("category") != "unknown":
                lines.append(f"🔍 علت: {_e(analysis.get('title'))}")
                if analysis.get("action"):
                    lines.append(f"🛠 اقدام: {_e(analysis.get('action'))}")
    if bid.proposal:
        lines.append(f"🤖 منبع متن: {_e(bid.proposal.generated_by)}")
    return "\n".join(lines)


def render_user_event(
    event: Event,
    *,
    full_proposal: bool = False,
    notify_on_skip: bool = False,
) -> str:
    """Compact, user-facing Telegram copy; diagnostics remain in console/admin logs."""
    if event.kind is EventKind.NEW_PROJECT:
        return ""
    if event.kind is EventKind.BID_SKIPPED and not notify_on_skip:
        return ""
    if event.kind is EventKind.ERROR:
        source = str(event.title or "").replace("خطا در منبع", "").strip()
        detail = str(event.body or "")
        analysis = analyze_error(detail)
        lines = ["⚠️ <b>در اجرای ربات مشکلی پیش آمد</b>"]
        if source:
            lines.append(f"سایت: <b>{_e(source)}</b>")
        if analysis.get("category") not in (None, "", "unknown"):
            if analysis.get("title"):
                lines.append(f"علت: {_e(str(analysis['title']))}")
            if analysis.get("action"):
                lines.append(f"اقدام پیشنهادی: {_e(str(analysis['action']))}")
        elif any(token in detail.casefold() for token in ("readtimeout", "timeout", "timed out")):
            lines.append("اتصال موقتاً پاسخ نداد؛ این چرخه بدون ارسال ناایمن متوقف شد و تلاش بعدی طبق زمان‌بندی انجام می‌شود.")
        elif any(token in detail for token in ("نشست", "کوکی", "احراز هویت", "ورود به حساب")):
            lines.append("وضعیت ورود سایت نیاز به بررسی دارد؛ از بخش «سایت‌ها» وضعیت حساب را بررسی کن.")
        else:
            lines.append("این چرخه با احتیاط متوقف شد. جزئیات فنی در کنسول و لاگ ادمین ثبت شده است.")
        lines.append("<i>جزئیات فنی برای جلوگیری از شلوغی در پیام تلگرام نمایش داده نمی‌شود.</i>")
        return "\n".join(lines)

    if event.kind is EventKind.DIGEST:
        return "📊 <b>گزارش فعالیت</b>\n" + _e(truncate(event.body or event.title, 2_500))

    if event.kind is EventKind.BID_SUBMITTED:
        parts = ["🚀 <b>پیشنهاد با موفقیت ثبت شد</b>"]
    elif event.kind is EventKind.BID_DRY_RUN:
        parts = ["🧪 <b>پیشنهاد آماده شد؛ هنوز ارسال نشده است</b>"]
    elif event.kind is EventKind.BID_SKIPPED:
        parts = ["⏭ <b>این پروژه بررسی شد و پیشنهاد ارسال نشد</b>"]
    else:
        return _e(truncate(event.body or event.title, 500))

    project = event.project or (event.bid.project if event.bid else None)
    if project is not None:
        parts.append(f"<b>{_e(project.title)}</b>")
        if project.url:
            parts.append(f"<a href=\"{_e(project.url)}\">مشاهده پروژه</a>")
    bid = event.bid
    if bid is not None:
        parts.append(f"💵 قیمت پیشنهادی: <b>{_e(format_toman(bid.amount))}</b>")
        if bid.delivery_days:
            parts.append(f"⏱ زمان تحویل: {to_persian_digits(str(bid.delivery_days))} روز")
        if bid.result and bid.result.message and event.kind is not EventKind.BID_SUBMITTED:
            parts.append(_e(truncate(bid.result.message, 240)))
        if full_proposal and bid.proposal and bid.proposal.text:
            parts.extend(["", "<b>متن پیشنهاد</b>", _e(truncate(bid.proposal.text, 2_800))])
    return "\n".join(parts)


def render_event(event: Event, *, full_proposal: bool = True) -> str:
    header = {
        EventKind.NEW_PROJECT: "🆕 پروژه جدید",
        EventKind.BID_SUBMITTED: "🚀 پیشنهاد ارسال شد",
        EventKind.BID_DRY_RUN: "🧪 پیشنهاد آماده شد (حالت آزمایشی)",
        EventKind.BID_SKIPPED: "⏭ پروژه رد شد",
        EventKind.ERROR: "⚠️ خطا",
        EventKind.DIGEST: "📊 گزارش",
    }.get(event.kind, event.kind.value)

    parts = [f"{header}", "──────────────"]
    if event.project:
        parts.append(_project_block(event.project))
        parts.append("──────────────")
    if event.bid:
        parts.append(_bid_block(event.bid))
    if event.body:
        parts.append("──────────────")
        parts.append(_e(truncate(event.body, 1_600)))
    if full_proposal and event.bid and event.bid.proposal and event.bid.proposal.text:
        parts.append("──────────────")
        parts.append("<b>متن پیشنهاد:</b>")
        parts.append(_e(truncate(event.bid.proposal.text, 3_200)))
    return "\n".join(p for p in parts if p)
