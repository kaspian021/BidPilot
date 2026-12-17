"""Read a project's budget from its *listing card* and work out which currency the site uses.

Some marketplaces (Ponisha) show the budget only on the list page, as a bare range with no
currency word: «از ۳۰,۰۰۰,۰۰۰ تا ۶۰,۰۰۰,۰۰۰». The card also holds other numbers (time left,
proposal count), so the money part is cut out first and only that is parsed.
"""

from __future__ import annotations

import re

from ..models import Budget
from ..pricing.budget import parse_budget
from ..text import clean_text, to_ascii_digits

#: currency codes a site profile may carry. Only toman/rial can be converted to the Toman the
#: rest of the bot works in; anything else is recorded but never turned into a made-up number.
CONVERTIBLE = {"toman", "rial"}

_MIN_PLAUSIBLE_TOMAN = 10_000
_MAX_PLAUSIBLE_TOMAN = 100 * 10**9

_SEP = r"[,٬،]"
_MONEY = rf"\d{{1,3}}(?:{_SEP}\d{{3}})+"  # a number written with thousands separators
_UNIT = r"(?:هزار\s*|میلیون\s*|ملیون\s*|میلیارد\s*)?(?:تومان|تومن|ریال)"
_NOT_MONEY_AFTER = r"(?!\s*(?:پیشنهاد|بازدید|بار|نفر|پروژه|ثبت|کاربر|دیدگاه|نظر|امتیاز|فریلنسر))"

_RANGE = re.compile(
    rf"(?:از\s*)?(?P<a>{_MONEY})\s*(?P<ua>{_UNIT})?\s*(?:تا|الی|[-–—])\s*(?P<b>{_MONEY})\s*(?P<ub>{_UNIT})?"
)
_UNITED_RANGE = re.compile(
    rf"(?:از\s*)?(?P<a>\d[\d,٬،.]*)\s*(?P<ua>{_UNIT})?\s*(?:تا|الی|[-–—])\s*(?P<b>\d[\d,٬،.]*)\s*(?P<ub>{_UNIT})"
)
_SINGLE_SEPARATED = re.compile(rf"(?P<a>{_MONEY}){_NOT_MONEY_AFTER}\s*(?P<ua>{_UNIT})?")
_SINGLE_UNITED = re.compile(rf"(?P<a>\d[\d,.٬،]*)\s*(?P<ua>{_UNIT})")

_FOREIGN = (
    ("usd", re.compile(r"\$|usd|دلار", re.I)),
    ("eur", re.compile(r"€|eur\b|یورو", re.I)),
)


def detect_currency(text: str, *, default: str = "toman") -> tuple[str, bool]:
    """(currency, assumed). ``assumed`` is True when the page never names a currency."""
    lowered = clean_text(text or "").lower()
    toman = len(re.findall(r"تومان|تومن", lowered))
    rial = len(re.findall(r"ریال", lowered))
    if toman or rial:
        return ("rial", False) if rial > toman else ("toman", False)
    for code, pattern in _FOREIGN:
        if pattern.search(lowered):
            return code, False
    return default, True


def listing_budget(card_text: str, *, currency: str = "toman") -> Budget | None:
    """Budget printed on one project card, in Toman — or None when there is none we can trust."""
    text = to_ascii_digits(clean_text(card_text or ""))
    if not text:
        return None
    if any(token in text for token in ("توافقی", "قابل مذاکره")) and not re.search(_MONEY, text):
        return Budget(negotiable=True, source_text=text[:200])
    if currency not in CONVERTIBLE:
        return None

    for pattern in (_RANGE, _UNITED_RANGE, _SINGLE_SEPARATED, _SINGLE_UNITED):
        match = pattern.search(text)
        if not match:
            continue
        money = match.group(0)
        # an explicit unit on the card wins over the site-wide guess
        is_rial = "ریال" in money or (currency == "rial" and not re.search(r"تومان|تومن", money))
        parsed = parse_budget(re.sub(r"ریال", "", money) if is_rial else money)
        if parsed is None or not parsed.is_known:
            continue
        low, high = parsed.lower or 0, parsed.upper or 0
        if is_rial:
            low, high = low // 10, high // 10
        if low < _MIN_PLAUSIBLE_TOMAN or high > _MAX_PLAUSIBLE_TOMAN:
            continue
        return Budget(min=low, max=high, source_text=money[:200])
    return None


__all__ = ["CONVERTIBLE", "detect_currency", "listing_budget"]
