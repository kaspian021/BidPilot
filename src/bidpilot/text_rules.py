"""One shared check for Persian proposal text.

Every marketplace keeps work and payment inside its own conversation page. A
text with a link, an email, a phone number or a Telegram/WhatsApp id is a ban
risk, so no draft leaves BidPilot without passing :func:`ensure_safe`.
"""

from __future__ import annotations

import re

#: pattern name -> (regex, Persian label shown to the user)
CONTACT_PATTERNS: tuple[tuple[str, str, str], ...] = (
    ("url", r"(?:https?://|www\.)\S+", "نشانی اینترنتی"),
    (
        "url",
        # lowercase on purpose: an uppercase tool name is not a link
        r"(?-i:(?<![\w@.-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
        r"(?:com|ir|net|org|io|dev|me|co|xyz|info|site|online|tech|app|ai|pro|store)"
        r"(?:/\S*)?)",
        "نشانی اینترنتی",
    ),
    ("email", r"[^\s@]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", "ایمیل"),
    ("phone", r"(?<!\d)0?9\d{9}(?!\d)", "شماره تلفن"),
    ("phone", r"(?<!\d)0\d{2,3}[\s\-]?\d{3,4}[\s\-]?\d{4}(?!\d)", "شماره تلفن"),
    (
        "telegram",
        r"(?:t\.me/|telegram\s*[:：]|(?:آیدی|آدرس|ای‌دی)\s*تلگرام|تلگرام\s*[:：])",
        "آیدی تلگرام",
    ),
    (
        "whatsapp",
        r"(?:wa\.me/|whatsapp\s*[:：]|(?:آیدی|آدرس|ای‌دی)\s*واتس\s?اپ|واتس\s?اپ\s*[:：])",
        "آیدی واتساپ",
    ),
    ("social", r"(?:instagram|اینستاگرام|@[A-Za-z0-9_]{3,})", "آیدی شبکه اجتماعی"),
)

_LABELS = {name: label for name, _pattern, label in CONTACT_PATTERNS}
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


class UnsafeTextError(ValueError):
    """The draft contains contact details a marketplace bans."""

    def __init__(self, pattern: str, label: str) -> None:
        self.pattern = pattern
        self.label = label
        super().__init__(f"متن پیشنهاد {label} دارد ({pattern})؛ سایت این را ممنوع کرده است.")


def find_contact_violation(text: str) -> str:
    """Return the first pattern name found (``""`` when the text is safe)."""
    cleaned = str(text or "").translate(_DIGITS)
    for name, pattern, _label in CONTACT_PATTERNS:
        if re.search(pattern, cleaned, re.IGNORECASE):
            return name
    return ""


def contact_issue(text: str) -> str:
    """Persian one-line reason, naming the pattern; empty when safe."""
    name = find_contact_violation(text)
    if not name:
        return ""
    label = _LABELS.get(name, name)
    return f"متن پیشنهاد {label} دارد ({name})؛ سایت این را ممنوع کرده و ریسک بن دارد."


def ensure_safe(text: str) -> str:
    """Return the text unchanged, or raise :class:`UnsafeTextError`."""
    name = find_contact_violation(text)
    if name:
        raise UnsafeTextError(name, _LABELS.get(name, name))
    return str(text)


def strip_contacts(text: str) -> str:
    """Remove banned fragments; used only on generated text, never on user input."""
    value = str(text or "")
    for _name, pattern, _label in CONTACT_PATTERNS:
        try:
            value = re.sub(pattern, " ", value, flags=re.IGNORECASE)
        except re.error:  # pragma: no cover - our own patterns compile
            continue
    value = re.sub(r"[ \t]{2,}", " ", value)
    return re.sub(r"\n{3,}", "\n\n", value).strip()


__all__ = [
    "CONTACT_PATTERNS",
    "UnsafeTextError",
    "contact_issue",
    "ensure_safe",
    "find_contact_violation",
    "strip_contacts",
]
