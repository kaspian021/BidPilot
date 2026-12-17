"""ParsKoders' proposal text rules.

The site keeps work and payment inside its own conversation page. A proposal
that carries a link, an email, a phone number, a Telegram/WhatsApp handle or a
social handle is a ban risk, so those patterns never reach the form.
"""

from __future__ import annotations

import re

from ..site_api import ProposalTextRules

#: every pattern that must never appear in a text sent to ParsKoders
CONTACT_PATTERNS: tuple[tuple[str, str], ...] = (
    ("url", r"(?:https?://|www\.)\S+"),
    ("email", r"[^\s@]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),
    ("mobile", r"(?<!\d)0?9\d{9}(?!\d)"),
    ("landline", r"(?<!\d)0\d{2,3}[\s\-]?\d{3,4}[\s\-]?\d{4}(?!\d)"),
    ("telegram", r"(?:t\.me/|(?<!\w)telegram(?!\w)|(?<![\u0600-\u06FF])تلگرام(?![\u0600-\u06FF]))"),
    ("whatsapp", r"(?:wa\.me/|(?<!\w)whatsapp(?!\w)|واتس\s?اپ|واتساپ)"),
    ("social", r"(?:instagram|اینستاگرام|@[A-Za-z0-9_]{3,})"),
)

PROMPT_RULES = (
    "- هیچ نشانی اینترنتی (http/https یا دامنه مثل site.com)، هیچ ایمیل، هیچ شماره تلفن، "
    "هیچ آیدی تلگرام/واتساپ و هیچ اشاره‌ای به تماس بیرون از سایت ننویس. "
    "ارتباط فقط داخل همین سایت و صفحه‌ی گفت‌وگو است."
)

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

#: regexes the cleaner removes before validation
STRIP_PATTERNS: tuple[str, ...] = (
    r"(?:https?://|www\.)\S+",
    r"[^\s@]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}",
    r"(?<![\w.])@[A-Za-z0-9_]{3,}",
    r"(?<![\w@.-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"(?:com|ir|net|org|io|dev|me|co|xyz|info|site|online|tech|app|ai|pro|store)(?:/\S*)?",
    r"(?<!\d)[0۰]?[9۹]\d{9}(?!\d)",
    r"(?<!\d)[0۰]\d{2,3}[\s\-]?\d{3,4}[\s\-]?\d{4}(?!\d)",
    r"(?:t\.me/|wa\.me/|(?<!\w)telegram(?!\w)|(?<![\u0600-\u06FF])تلگرام(?![\u0600-\u06FF])"
    r"|(?<!\w)whatsapp(?!\w)|واتس\s?اپ|واتساپ)",
)

TEXT_RULES = ProposalTextRules(
    prompt_rules=PROMPT_RULES,
    banned=CONTACT_PATTERNS,
    strip=STRIP_PATTERNS,
    min_answer_chars=60,
)


def find_contact_violation(text: str) -> str:
    cleaned = str(text or "").translate(_DIGITS)
    for name, pattern in CONTACT_PATTERNS:
        if re.search(pattern, cleaned, re.IGNORECASE):
            return name
    return ""


def contact_issue(text: str) -> str:
    name = find_contact_violation(text)
    if not name:
        return ""
    return f"متن پیشنهاد اطلاعات تماس دارد ({name})؛ سایت این را ممنوع کرده و ریسک بن دارد."


__all__ = [
    "CONTACT_PATTERNS",
    "PROMPT_RULES",
    "STRIP_PATTERNS",
    "TEXT_RULES",
    "contact_issue",
    "find_contact_violation",
]
