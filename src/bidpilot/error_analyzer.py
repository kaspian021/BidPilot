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
        re.compile(r"حالت مهمان|به‌?عنوان مهمان|guest view|not_logged_in", re.IGNORECASE),
        "auth_expired",
        "سایت تو را مهمان دید؛ نشست ورود این مرورگر معتبر نیست.",
        "در /market دوباره وارد همین سایت شو (پنجره را نبند تا ذخیره شود) و با /test بررسی کن.",
    ),
    (
        re.compile(
            r"(?:پیشنهاد(?:\s*موردنظرش)?\s*را\s*انتخاب\s*کرده|پروژه.*(?:بسته|بایگانی|لغو|واگذار)|"
            r"مهلت.*(?:پایان|تمام)|دیگر\s*پیشنهاد\s*نمی.?پذیرد|project[_ ]closed)",
            re.IGNORECASE,
        ),
        "project_closed",
        "این پروژه دیگر پیشنهاد نمی‌پذیرد (بسته، واگذارشده یا مهلتش تمام شده).",
        "نیازی به اقدام نیست؛ ربات سراغ پروژهٔ بعدی می‌رود.",
    ),
    (
        re.compile(r"کپچا|captcha|ربات\s*نیستید|تأیید\s*امنیتی|verify you are human", re.IGNORECASE),
        "captcha",
        "سایت برای ارسال پیشنهاد تأیید انسانی (کپچا) خواست.",
        "ربات کپچا را دور نمی‌زند. یک‌بار پیشنهاد را دستی در سایت بفرست؛ ربات این منبع را موقتاً نگه می‌دارد.",
    ),
    (
        re.compile(
            r"HTTP\s*429|Too Many Requests|تعداد\s*درخواست.*زیاد|درخواست.*بیش\s*از\s*حد", re.IGNORECASE
        ),
        "rate_limited",
        "سایت به‌خاطر تعداد زیاد درخواست موقتاً جلوی ربات را گرفت.",
        "ربات خودش مکث می‌کند و دوباره تلاش می‌کند؛ سرعت را کم‌تر کن اگر تکرار شد.",
    ),
    (
        re.compile(
            r"(?:حساب|پروفایل).*(?:مسدود|تعلیق|بسته\s*شده|محدود\s*شده)|مسدود\s*شد|account.*(?:suspended|blocked|banned)",
            re.IGNORECASE,
        ),
        "account_blocked",
        "سایت حساب تو را محدود یا مسدود اعلام کرد.",
        "وارد خود سایت شو و پیام یا دلیل محدودیت را ببین؛ تا رفع آن ارسال خودکار نتیجه نمی‌دهد.",
    ),
    (
        re.compile(
            r"(?:تکمیل|کامل).*(?:پروفایل|مشخصات|هویت)|(?:پروفایل|مشخصات).*(?:ناقص|تکمیل)|تأیید\s*(?:هویت|شماره|ایمیل)|"
            r"profile.*incomplete",
            re.IGNORECASE,
        ),
        "profile_incomplete",
        "سایت تکمیل پروفایل یا تأیید هویت/شماره را لازم دانست.",
        "پروفایل را در خود سایت کامل کن؛ بعد از آن ربات دوباره می‌تواند پیشنهاد بفرستد.",
    ),
    (
        re.compile(
            r"اطلاعات\s*تماس|شماره\s*تماس|لینک.*(?:مجاز\s*نیست|ممنوع)|متن.*(?:مجاز\s*نیست|رد\s*شد)",
            re.IGNORECASE,
        ),
        "text_rejected",
        "سایت متن پیشنهاد را نپذیرفت (مثلاً لینک یا اطلاعات تماس داشت).",
        "ربات متن را برای همین سایت پاک‌سازی می‌کند؛ اگر تکرار شد، متن /style را کوتاه‌تر و بدون لینک کن.",
    ),
    (
        re.compile(r"مبلغ.*(?:خارج|بازه|کمتر|بیشتر|نامعتبر)|amount.*(?:range|invalid)", re.IGNORECASE),
        "amount_rejected",
        "سایت مبلغ پیشنهادی را نپذیرفت (خارج از بازهٔ مجاز).",
        "درصد قیمت را در /style بررسی کن؛ ربات مبلغ را داخل بازهٔ بودجه نگه می‌دارد.",
    ),
    (
        re.compile(
            r"proposal_trigger_not_found|proposal_form_fields_missing|چیدمان.*(?:عوض|تغییر)", re.IGNORECASE
        ),
        "form_changed",
        "ظاهر فرم پیشنهاد در سایت عوض شده یا پیدا نشد؛ هیچ پیشنهادی ثبت نشد.",
        "اگر برای همهٔ پروژه‌ها تکرار شد، نمونهٔ جدید صفحه را بفرست تا مسیر سایت به‌روز شود.",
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


#: structured ``reason_code`` values the site adapters set -> analyzer text that matches a rule
_CODE_TEXT = {
    "not_logged_in": "not_logged_in",
    "login_required": "نشست منقضی شده",
    "web_session_guest": "not_logged_in",
    "web_session_unproven": "not_logged_in",
    "listing_login_redirect": "نشست منقضی شده",
    "no_tokens": "اعتبار کافی نیست",
    "captcha_detected": "captcha",
    "proposal_trigger_not_found": "proposal_trigger_not_found",
    "proposal_form_fields_missing": "proposal_form_fields_missing",
    "project_closed": "project_closed",
}

#: the session is gone: stop this site's batch and ask the user to log in again
AUTH_CATEGORIES = frozenset({"auth_expired"})
#: the ACCOUNT cannot bid any more today/now: stop this site's batch, one message
ACCOUNT_STOP_CATEGORIES = frozenset(
    {"subscription_expired", "insufficient_credit", "daily_limit", "account_blocked", "profile_incomplete"}
)


def analyze_error(
    raw_message: str,
    *,
    html_snippet: str = "",
    status_code: int | None = None,
    reason_code: str | None = None,
) -> dict[str, str]:
    """Classify a raw error and return a user-friendly Persian explanation.

    Returns dict with keys: category, title, message, action, raw.
    The LLM hook is intentionally not called here synchronously — pipeline
    latency is critical, so we use heuristics first and let the caller decide
    when to invoke the model for unknown errors.
    """
    text = f"{raw_message} {html_snippet}".strip()
    code_text = _CODE_TEXT.get(str(reason_code or "").strip())
    if code_text:
        text += f" {code_text}"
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
