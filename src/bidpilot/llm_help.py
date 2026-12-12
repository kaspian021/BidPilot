"""Turn raw AI-provider failures into calm, actionable messages for the *user*.

The user's own API key writes their proposals, so its problems (empty credit,
rate limit, rejected key, blocked region) are the user's to know about — never
a raw JSON blob, and never a forced flow: the key panel is only offered.
"""

from __future__ import annotations

from html import escape

MARKER = "🤖 <b>مشکل در سرویس هوش مصنوعی شما</b>"

WHY_KEY = (
    "ربات برای نوشتن متن پیشنهاد، تحلیل پروژه و لحن حرفه‌ای از کلید هوش مصنوعی خودِ شما استفاده می‌کند؛ "
    "به همین دلیل اعتبار و محدودیت‌های آن کلید روی کار شما اثر می‌گذارد."
)


def classify(error: str) -> str:
    text = str(error or "")
    low = text.lower()
    if (
        any(
            token in low
            for token in (
                "insufficient",
                "billing",
                "credit",
                "exceeded your current quota",
                "payment required",
                "balance",
                "quota",
            )
        )
        or "402" in text
    ):
        if "per minute" not in low and "rate" not in low:
            return "quota"
    if "429" in text or "rate limit" in low or "too many requests" in low:
        return "rate"
    if "401" in text or "invalid api key" in low or "incorrect api key" in low or "unauthorized" in low:
        return "auth"
    if "403" in text or "forbidden" in low:
        return "blocked"
    if "404" in text or ("model" in low and "not found" in low):
        return "model"
    if "timeout" in low or "timed out" in low or "getaddrinfo" in low or "connect" in low:
        return "network"
    return "other"


_BODY = {
    "quota": (
        "اعتبار یا سهمیهٔ کلید فعلی شما تمام شده است.\n"
        "می‌توانی کلید دیگری ثبت کنی یا اعتبار همین سرویس را شارژ کنی."
    ),
    "rate": (
        "سرویس هوش مصنوعی شما موقتاً به‌خاطر تعداد درخواست زیاد محدود شده است.\n"
        "معمولاً بعد از چند دقیقه خودش درست می‌شود؛ ربات تا آن موقع از متن آماده استفاده می‌کند."
    ),
    "auth": "کلید هوش مصنوعی شما از طرف سرویس پذیرفته نشد (نامعتبر یا حذف‌شده).",
    "blocked": (
        "سرویس هوش مصنوعی به این اتصال اجازهٔ دسترسی نداد (برخی سرویس‌ها از ایران محدود هستند).\n"
        "پروکسی را تنظیم کن یا سرویس دیگری انتخاب کن."
    ),
    "model": "مدل انتخاب‌شده در دسترس نیست. یک مدل دیگر انتخاب کن.",
    "network": "ارتباط با سرویس هوش مصنوعی برقرار نشد. اتصال اینترنت یا پروکسی را بررسی کن.",
    "other": "سرویس هوش مصنوعی پاسخ درستی نداد.",
}


def user_message(error: str, *, fallback_note: bool = True) -> str:
    kind = classify(error)
    lines = [MARKER, _BODY[kind]]
    if fallback_note:
        lines.append("<i>تا رفع مشکل، پیشنهادها از قالب آماده ساخته می‌شوند.</i>")
    lines.append(f"\nℹ️ {WHY_KEY}")
    lines.append("این یک اطلاع‌رسانی است و اجباری نیست؛ هر زمان خواستی می‌توانی /llm را بزنی.")
    return "\n".join(lines)


def keyboard(error: str) -> dict:
    kind = classify(error)
    rows = [[{"text": "🔑 افزودن یا تغییر کلید هوش مصنوعی", "callback_data": "cmd:llm"}]]
    if kind == "blocked":
        rows.append([{"text": "🔌 تنظیم پروکسی", "callback_data": "llm:proxy"}])
    if kind in {"rate", "network", "other", "auth", "model"}:
        rows.append([{"text": "🔁 تست اتصال", "callback_data": "llm:test"}])
    return {"inline_keyboard": rows}


def short(error: str) -> str:
    """One line for digests; never the raw provider text."""
    return escape(_BODY[classify(error)].split("\n")[0])
