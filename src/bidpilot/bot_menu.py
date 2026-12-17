"""Short Persian texts and buttons for the Telegram menu.

Pure strings and dicts only: no network, no store, no site code. The bot layer
calls these; tests read them. One idea per message, three doors on the home
screen, the same few emoji everywhere.
"""

from __future__ import annotations

from collections.abc import Iterable
from html import escape
from typing import Any

BRAND = "BidPilot"


def money(amount: int | float | None) -> str:
    """Toman with Persian thousands separators."""
    try:
        value = int(round(float(amount or 0)))
    except (TypeError, ValueError):
        value = 0
    return f"{value:,}".replace(",", "٬") + " تومان"


def home_text() -> str:
    return (
        f"<b>{BRAND}</b>\n"
        "یکی از سه بخش را انتخاب کن.\n\n"
        "📁 پروژه‌ها — پیشنهاد فریلنسری\n"
        "💼 آگهی‌های شغلی — کار تمام‌وقت\n"
        "👤 حساب‌های من — ورود هر سایت"
    )


def home_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "📁 پروژه‌ها", "callback_data": "menu:projects"}],
            [{"text": "💼 آگهی‌های شغلی", "callback_data": "menu:jobs"}],
            [{"text": "👤 حساب‌های من", "callback_data": "menu:accounts"}],
            [{"text": "❓ راهنما", "callback_data": "cmd:help"}],
        ]
    }


def projects_text() -> str:
    return "📁 <b>پروژه‌ها</b>\nیک سایت را انتخاب کن تا پروژه‌های تازه را ببینم."


def projects_keyboard(sites: Iterable[tuple[str, str]]) -> dict[str, Any]:
    rows = [[{"text": f"🌐 {label}", "callback_data": f"projects:site:{name}"}] for name, label in sites]
    rows.append([{"text": "↩️ منو", "callback_data": "menu:home"}])
    return {"inline_keyboard": rows}


def accounts_text() -> str:
    return (
        "👤 <b>حساب‌های من</b>\n"
        "وضعیت ورود هر سایت این‌جاست.\n"
        "ورود در مرورگر همین دستگاه انجام می‌شود؛ رمز و کد را نمی‌بینم."
    )


def account_row(site: str, label: str, connected: bool) -> str:
    mark = "✅ متصل" if connected else "⛔ نیاز به ورود"
    return f"• {escape(label)} — {mark}"


def accounts_keyboard(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    buttons: list[list[dict[str, str]]] = []
    for row in rows:
        site = str(row.get("site") or "")
        label = str(row.get("label") or site)
        suffix = "دوباره" if row.get("connected") else ""
        buttons.append(
            [
                {
                    "text": f"🔐 ورود به {label}" + (f" ({suffix})" if suffix else ""),
                    "callback_data": f"login:{site}",
                }
            ]
        )
    buttons.append([{"text": "⚙️ تنظیمات پروفایل", "callback_data": "profile:setup"}])
    buttons.append([{"text": "↩️ منو", "callback_data": "menu:home"}])
    return {"inline_keyboard": buttons}


def jobs_text(entries: Iterable[dict[str, Any]] | None = None) -> str:
    lines = ["💼 <b>آگهی‌های شغلی</b>", "یک سایت را انتخاب کن تا آگهی‌های هم‌خوان با مهارت‌هایت را بیاورم."]
    for entry in entries or []:
        state = "روشن" if entry.get("enabled") else "خاموش"
        lines.append(f"• {escape(str(entry.get('label') or ''))} — {state}")
    return "\n".join(lines)


def board_label(enabled: bool, label: str) -> str:
    return f"{'✅' if enabled else '⛔'} {label}" + ("" if enabled else " — خاموش")


def jobs_keyboard(entries: Iterable[dict[str, Any]]) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = []
    for entry in entries:
        name = str(entry.get("name") or "")
        label = str(entry.get("label") or name)
        enabled = bool(entry.get("enabled"))
        rows.append(
            [
                {
                    "text": board_label(enabled, label),
                    "callback_data": f"jobs:board:{name}" if enabled else f"jobs:off:{name}",
                }
            ]
        )
    rows.append([{"text": "↩️ منو", "callback_data": "menu:home"}])
    return {"inline_keyboard": rows}


def disabled_board_text(label: str) -> str:
    return f"⛔ «{escape(label)}» در تنظیمات خاموش است. برای روشن‌کردن، به مدیر بگو."


def job_card_text(index: int, job: Any, score: int, matched: Iterable[str]) -> str:
    lines = [f"<b>{index}. {escape(str(job.title or 'بدون عنوان'))}</b>"]
    place = " · ".join(part for part in (job.company, job.city) if str(part or "").strip())
    if place:
        lines.append(escape(place))
    skills = "، ".join(matched) or "—"
    lines.append(f"امتیاز {score} · مهارت‌های هم‌خوان: {escape(skills)}")
    return "\n".join(lines)


def job_card_keyboard(url: str) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": "📄 مشاهده آگهی", "url": url}]]}


def jobs_empty_text() -> str:
    return "آگهی هم‌خوانی پیدا نشد. بعداً دوباره سر بزن."


def draft_text(draft: dict[str, Any]) -> str:
    """The proposal as one copy-ready block, with its separate form fields."""
    reason = str(draft.get("reason") or "").strip()
    return (
        f"📝 <b>پیش‌نمایش پیشنهاد</b>\n"
        f"سایت: {escape(str(draft.get('site_label') or ''))}\n"
        f"پروژه: {escape(str(draft.get('title') or ''))}\n\n"
        f"<pre>{escape(str(draft.get('message') or ''))}</pre>\n\n"
        f"💰 مبلغ: {money(draft.get('amount'))}\n"
        f"⏱ تحویل: {int(draft.get('days') or 0)} روز\n"
        f"📅 اعتبار پیشنهاد: {int(draft.get('valid_days') or 0)} روز\n"
        f"🔒 سپرده: {int(draft.get('escrow_percent') or 0)}٪\n"
        f"🛡 تضمین: {int(draft.get('guarantee_percent') or 0)}٪" + (f"\n{escape(reason)}" if reason else "")
    )


def draft_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "✏️ ویرایش متن", "callback_data": "draft:edit"}],
            [{"text": "🔄 دوباره بساز", "callback_data": "draft:again"}],
            [{"text": "✅ تایید (فقط آزمون)", "callback_data": "draft:confirm"}],
            [{"text": "↩️ منو", "callback_data": "menu:home"}],
        ]
    }


def confirm_text(site_label: str, title: str, live: bool) -> str:
    if live:
        return "⚠️ ارسال واقعی روشن است.\nاین کار ۱ اعتبار از سهمیهٔ تو کم می‌کند.\nبرای ادامه دوباره تأیید کن."
    return f"✅ {site_label} · {title}\nپیشنهاد ساخته شد ولی چیزی ارسال نشد؛ ارسال واقعی خاموش است."


def confirm_live_blocked_text() -> str:
    return "⛔ در این نسخه ارسال واقعی انجام نمی‌شود. چیزی ثبت نشد."


def edit_prompt_text() -> str:
    return "متن تازهٔ پیشنهاد را بفرست."


def error_line(next_step: str = "دوباره تلاش کن.") -> str:
    return f"❌ انجام نشد. {next_step}"
