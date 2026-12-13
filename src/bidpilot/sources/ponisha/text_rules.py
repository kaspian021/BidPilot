"""Ponisha's proposal text rules and title/description cleaning.

Ponisha bans outside contact details in a bid: a link, an email, a phone
number, a Telegram or WhatsApp handle. The rules live here, with the site.
The page title also arrives with a breadcrumb sentence, and the bottom of the
page lists related projects — both shapes are this site's, so both are here.
"""

from __future__ import annotations

import re

from ..site_api import ProposalTextRules

#: every pattern that must never appear in a text sent to Ponisha
CONTACT_PATTERNS: tuple[tuple[str, str], ...] = (
    ("url", r"(?:https?://|www\.)\S+"),
    ("email", r"[^\s@]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),
    ("mobile", r"(?<!\d)0?9\d{9}(?!\d)"),
    ("landline", r"(?<!\d)0\d{2,3}[\s\-]?\d{3,4}[\s\-]?\d{4}(?!\d)"),
    # A standalone word only: «ربات تلگرامی» is a topic, not a contact detail.
    ("telegram", r"(?:t\.me/|(?<!\w)telegram(?!\w)|(?<![\u0600-\u06FF])تلگرام(?![\u0600-\u06FF]))"),
    ("whatsapp", r"(?:wa\.me/|(?<!\w)whatsapp(?!\w)|واتس\s?اپ|واتساپ)"),
    ("social", r"(?:instagram|اینستاگرام|@[A-Za-z0-9_]{3,})"),
)

#: Ponisha's own rule, appended to the proposal system prompt
PROMPT_RULES = (
    "- هیچ نشانی اینترنتی (http/https یا دامنه مثل site.com)، هیچ ایمیل، هیچ شماره تلفن، "
    "هیچ آیدی تلگرام/واتساپ و هیچ اشاره‌ای به تماس بیرون از سایت ننویس. "
    "ارتباط فقط داخل همین سایت است."
)

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

#: regexes the cleaner removes from a generated text before validation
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

#: Ponisha puts a whole breadcrumb sentence in the same <h1> as the project name
_TITLE_BREADCRUMB = re.compile(
    r"\s*(?:ثبت\s*شده\s*در|ثبت‌شده\s*در)\s*دسته\s*بندی.*$", re.DOTALL
)
_TITLE_PREFIX = re.compile(r"^\s*پروژه\s*[:\-–—]?\s*")
#: the related-projects block at the bottom of a project page
_RELATED_BLOCK_MARKERS = ("آخرین پروژه های", "آخرین پروژه‌های")


def normalise_digits(text: str) -> str:
    return str(text or "").translate(_DIGITS)


def find_contact_violation(text: str) -> str:
    """Name of the first forbidden contact pattern in *text* (empty when clean)."""
    cleaned = normalise_digits(text or "")
    for name, pattern in CONTACT_PATTERNS:
        if re.search(pattern, cleaned, re.IGNORECASE):
            return name
    return ""


def strip_contact_details(text: str) -> str:
    """Remove every contact detail the site bans, before validation."""
    value = str(text or "")
    for pattern in STRIP_PATTERNS:
        value = re.sub(pattern, " ", value, flags=re.IGNORECASE)
    value = re.sub(r"[ \t]{2,}", " ", value)
    value = re.sub(r" ?\n ?", "\n", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


def contact_issue(text: str) -> str:
    """The Persian refusal for one text (empty when clean)."""
    name = find_contact_violation(text)
    if not name:
        return ""
    return f"متن پیشنهاد اطلاعات تماس دارد ({name})؛ سایت این را ممنوع کرده و ریسک بن دارد."


def clean_project_title(title: str) -> str:
    """The project name only: no «پروژه …» prefix and no breadcrumb suffix."""
    from ..html_parser import clean_text

    text = clean_text(title or "")
    if _TITLE_BREADCRUMB.search(text):
        text = _TITLE_BREADCRUMB.sub("", text)
        text = _TITLE_PREFIX.sub("", text)
    return text.strip(" :،,؛;|")


def cut_related_projects(text: str) -> str:
    """Never take a description from the «آخرین پروژه های» block."""
    value = text or ""
    for marker in _RELATED_BLOCK_MARKERS:
        index = value.find(marker)
        if index > 0:
            value = value[:index]
    return value.strip()


__all__ = [
    "CONTACT_PATTERNS",
    "PROMPT_RULES",
    "STRIP_PATTERNS",
    "TEXT_RULES",
    "clean_project_title",
    "contact_issue",
    "cut_related_projects",
    "find_contact_violation",
    "normalise_digits",
    "strip_contact_details",
]
