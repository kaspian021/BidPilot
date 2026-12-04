"""AI-assisted error analysis — turns raw site/LLM messages into clear Persian user guidance."""

from __future__ import annotations

import logging
import re

log = logging.getLogger(__name__)

# Known patterns -> (category, user_message, action)
_KNOWN: list[tuple[re.Pattern[str], str, str, str]] = [
    (
        re.compile(r"no column named|OperationalError|ذخیره.?ی محلی", re.IGNORECASE),
        "local_db",
        "پیشنهاد در سایت ثبت شد ولی ذخیره‌ی آن در دیتابیس محلی شکست خورد.",
        "نیازی به ارسال دوباره نیست؛ ربات از روی صفحهٔ سایت تکراری‌ها را تشخیص می‌دهد. ربات را یک‌بار ری‌استارت کن تا دیتابیس خودکار ارتقا یابد.",
    ),
    (
        re.compile(r"فرم\s*پیشنهاد.*باز\s*نشد", re.IGNORECASE),
        "form_not_opened",
        "صفحهٔ سایت کند بارگذاری شد و فرم پیشنهاد باز نشد؛ هیچ پیشنهادی ثبت نشد.",
        "ربات همین پروژه را کمی بعد با همان متن دوباره امتحان می‌کند و توکن هوش مصنوعی دوباره خرج نمی‌شود.",
    ),
    (
        re.compile(r"دکمه.*ارسال.*(?:پیدا|دیده)", re.IGNORECASE),
        "submit_button_missing",
        "فرم پر شد ولی دکمهٔ «ارسال پیشنهاد» در صفحه دیده نشد؛ هیچ پیشنهادی ثبت نشد.",
        "ربات خودش دوباره تلاش می‌کند. اگر برای همهٔ پروژه‌ها تکرار شد، معمولاً صفحهٔ سایت کند باز می‌شود یا چیدمانش عوض شده؛ "
        "اسکرین‌شات در data/browser_debug است و برای بررسی بفرستش.",
    ),
    (
        re.compile(r"TargetClosed|browser has been closed|مرورگر.*بسته", re.IGNORECASE),
        "browser_closed",
        "مرورگر داخلی ربات وسط ارسال بسته شد؛ پیشنهادی ثبت نشد.",
        "معمولاً با ری‌استارت ربات یا دور بعدی درست می‌شود. اگر پنجرهٔ Chromium را خودت بستی، دوباره /run بزن.",
    ),
    (
        re.compile(r"پس از کلیک.*(?:هیچ درخواستی|پیام داد)|click_sent_no_request", re.IGNORECASE),
        "form_rejected",
        "سایت پس از کلیک روی «ارسال» درخواستی نپذیرفت و پیشنهاد ثبت نشد.",
        "پیام خود سایت در همین گزارش آمده و اسکرین‌شات در data/browser_debug ذخیره شده است. تا ۴۵ دقیقه همین پروژه دوباره تلاش نمی‌شود.",
    ),
    (
        re.compile(r"اشتراک.*(?:پایان|اتمام|منقضی|تمام)", re.IGNORECASE),
        "subscription_expired",
        "اشتراک پارس‌کدرز شما به پایان رسیده است.",
        "برای ادامهٔ ارسال پیشنهاد، اشتراک خود را در سایت تمدید کنید. تا تمدید نشود، رصد متوقف می‌ماند.",
    ),
    (
        re.compile(r"اعتبار.*کافی.*نیست|اعتبار.*ندارید", re.IGNORECASE),
        "insufficient_credit",
        "اعتبار حساب شما برای ارسال پیشنهاد کافی نیست.",
        "حساب خود را شارژ کنید یا اشتراک تهیه کنید.",
    ),
    (
        re.compile(
            r"سقف.*ارسال|محدودیت.*روزانه|ظرفیت.*ارسال|روزانه.*فقط.*(?:یک|1|۱)|پیشنهاد\s*روزانه.*(?:پایان|اتمام|تمام)",
            re.IGNORECASE,
        ),
        "daily_limit",
        "سهمیهٔ پیشنهاد روزانهٔ حساب شما در سایت تمام شده است.",
        "ربات تا ریست روزانه صبر می‌کند و خودش دوباره امتحان می‌کند؛ برای ارسال بیشتر، عضویت خود را در سایت ارتقا بده.",
    ),
    (
        re.compile(r"قبل[اًا].*پیشنهاد", re.IGNORECASE),
        "already_bid",
        "شما قبلاً برای این پروژه پیشنهاد داده‌اید.",
        "نیازی به اقدام نیست.",
    ),
    (
        re.compile(r"javascript|جاوا اسکریپت.*(?:فعال|غیر فعال)", re.IGNORECASE),
        "javascript_required",
        "سایت اجرای JavaScript در مرورگر را لازم دانست.",
        "این معمولاً موقتی است؛ سیستم پس از مکث خودکار دوباره تلاش می‌کند.",
    ),
    (
        re.compile(r"احراز هویت|نشست.*منقضی|وارد.*حساب", re.IGNORECASE),
        "auth_expired",
        "نشست ورود شما منقضی شده است.",
        "کوکی/ورود را در /market به‌روزرسانی و با /test بررسی کنید.",
    ),
    (
        re.compile(r"CSRF|توکن.*امنیتی|Page Expired|419", re.IGNORECASE),
        "csrf_error",
        "توکن امنیتی فرم رد شد (ممکن است فرم قدیمی باشد).",
        "در اجرای بعدی خودکار دوباره تلاش می‌شود.",
    ),
    (
        re.compile(r"پاسخ.*(?:دریافت نشد|نداد|نفرستاد)|timeout|تایم.?اوت|زمان.*تمام", re.IGNORECASE),
        "timeout",
        "پاسخ سایت به موقع دریافت نشد (ممکن است درخواست ثبت شده باشد).",
        "وضعیت پروژه را دستی در سایت بررسی کنید؛ برای جلوگیری از تکرار، دوباره تلاش نشد.",
    ),
]


def analyze_error(
    raw_message: str, *, html_snippet: str = "", status_code: int | None = None
) -> dict[str, str]:
    """Classify a raw error and return a user-friendly Persian explanation.

    Returns dict with keys: category, title, message, action, raw.
    The LLM hook is intentionally not called here synchronously — pipeline
    latency is critical, so we use heuristics first and let the caller decide
    when to invoke the model for unknown errors.
    """
    text = f"{raw_message} {html_snippet}".strip()
    if status_code:
        text += f" HTTP {status_code}"

    for pattern, category, title, action in _KNOWN:
        if pattern.search(text):
            return {
                "category": category,
                "title": title,
                "message": f"{title} {action}",
                "action": action,
                "raw": raw_message[:300],
            }

    # Unknown: provide a generic but still helpful message
    # (caller may optionally invoke LLM later for deeper analysis)
    if status_code and 400 <= status_code < 500:
        return {
            "category": "client_error",
            "title": f"سایت درخواست را رد کرد (HTTP {status_code}).",
            "message": f"سایت درخواست را رد کرد (HTTP {status_code}): {raw_message[:180]}",
            "action": "پیام کامل در لاگ ثبت شد؛ اگر تکرار شد، جزئیات را بررسی کنید.",
            "raw": raw_message[:300],
        }
    if status_code and status_code >= 500:
        return {
            "category": "server_error",
            "title": "خطای سرور سایت (موقتی).",
            "message": "سایت فعلاً خطای داخلی دارد؛ در دور بعدی دوباره تلاش می‌شود.",
            "action": "نیازی به اقدام دستی نیست.",
            "raw": raw_message[:300],
        }

    return {
        "category": "unknown",
        "title": "خطای نامشخص هنگام ارسال پیشنهاد.",
        "message": raw_message[:200] or "دلیل مشخصی از سایت دریافت نشد.",
        "action": "جزئیات در لاگ ثبت شد؛ در صورت تکرار با پشتیبانی تماس بگیرید.",
        "raw": raw_message[:300],
    }


def format_for_user(analysis: dict[str, str], *, with_action: bool = True) -> str:
    """One-line or two-line Persian message for Telegram/log."""
    title = analysis.get("title", "")
    action = analysis.get("action", "")
    if with_action and action and action not in title:
        return f"{title} {action}"
    return title


async def analyze_with_llm(
    raw_message: str,
    llm_client=None,
    *,
    system_prompt: str = "",
    context: dict | None = None,
) -> dict[str, str] | None:
    """Ask the user's own LLM to diagnose a failure from the error text *and* what the page showed.

    ``context`` is the small snapshot taken by the browser (path, title, visible notices, first
    700 chars of visible text). Secrets never reach it. Returns None on any problem, so the
    caller falls back to the rule-based text.
    """
    if llm_client is None:
        return None
    try:
        from .logging_utils import scrub_sensitive

        snapshot = ""
        if context:
            snapshot = scrub_sensitive(
                "صفحهٔ دیده‌شده در مرورگر:\n"
                f"- مسیر: {context.get('path', '')}\n"
                f"- عنوان: {context.get('title', '')}\n"
                f"- پیام‌های نمایان: {' | '.join(context.get('notices') or [])}\n"
                f"- ابتدای متن صفحه: {context.get('text_head', '')}\n"
            )
        prompt = (
            "ربات BidPilot هنگام ارسال خودکار پیشنهاد به یک سایت فریلنسری با مشکل روبه‌رو شد. "
            "با توجه به خطا و آنچه در صفحه دیده شد، علت واقعی را بگو.\n"
            f"خطای ربات: {raw_message[:500]}\n{snapshot}\n"
            "قواعد: فقط از شواهد بالا استفاده کن و حدس بی‌پایه نزن؛ اگر شواهد کافی نیست بنویس "
            "«علت از روی صفحه مشخص نیست». لحن دوستانه و حرفه‌ای، فارسی روان، بدون اصطلاح فنی.\n"
            "خروجی فقط JSON با کلیدهای: title (علت در یک جمله)، action (کاری که کاربر باید بکند، "
            "یا «نیازی به اقدام نیست»)، retry (یکی از: auto, later, user)"
        )
        system = system_prompt or "تو دستیار پشتیبانی فارسی BidPilot هستی و فقط JSON برمی‌گردانی."
        resp = await llm_client.complete(system, prompt, max_tokens=300)
        from .jsonparse import parse_json_object

        data = parse_json_object(resp.text)
        if isinstance(data, dict) and data.get("title"):
            return {
                "category": "llm_analyzed",
                "title": str(data.get("title", ""))[:220],
                "message": f"{data.get('title', '')} {data.get('action', '')}".strip(),
                "action": str(data.get("action", ""))[:220],
                "retry": str(data.get("retry", ""))[:10],
                "raw": raw_message[:300],
            }
    except Exception as exc:
        log.debug("LLM error analysis failed: %s", exc)
    return None
