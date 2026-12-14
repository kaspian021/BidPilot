"""Write one honest, copy-ready Persian proposal.

Four short parts, always:

1. the project's own subject, named back in the first person;
2. two or three lines on how it gets done, with the tools from the profile;
3. what the employer receives at the end, plus the price and delivery time;
4. one closing line that invites a short question.

The writer never invents experience, clients or prices. When the project is far
from the stored skills it says so in one line instead of pitching.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from ..config import Profile
from ..job_match import SYNONYMS, _ALIAS_TO_SKILL, _contains, normalise
from ..text import to_persian_digits
from ..text_rules import ensure_safe

#: how each kind of work is done — sentences are filled with the user's tools
_KIND_WORDS: dict[str, tuple[str, ...]] = {
    "bot": ("ربات", "بات", "bot", "تلگرام", "telegram", "واتساپ", "whatsapp"),
    "site": ("سایت", "وبسایت", "وب سایت", "website", "web", "فروشگاه", "وردپرس", "wordpress"),
    "app": ("اپلیکیشن", "اپلیکیشن موبایل", "app", "اندروید", "android", "ios", "flutter", "ری‌اکت نیتیو"),
    "ai": ("هوش مصنوعی", "ai", "مدل زبانی", "llm", "ایجنت", "agent", "چت‌بات", "chatbot"),
    "data": ("داده", "اسکرپ", "scrap", "دیتا", "اکسل", "excel", "تحلیل", "گزارش", "پایتون"),
    "fix": ("رفع", "باگ", "bug", "خطا", "ارور", "error", "دیباگ", "debug", "بهینه"),
}

_KIND_DAYS = {"bot": 10, "site": 14, "app": 21, "ai": 14, "data": 7, "fix": 3, "other": 10}

_STEP_TEMPLATES: dict[str, tuple[str, str]] = {
    "bot": (
        "اول جریان گفت‌وگو و منو را ساده و روشن می‌بندم، بعد ربات را با {tools} می‌نویسم "
        "و داده را مرتب نگه می‌دارم.",
        "پرداخت، پنل مدیریت و پیام‌های خطا را مرحله‌به‌مرحله اضافه می‌کنم و هر مرحله را تست می‌کنم.",
    ),
    "site": (
        "اول ساختار صفحه‌ها و مدل داده را می‌بندم، بعد بک‌اند را با {tools} می‌نویسم.",
        "رابط کاربری را تمیز و موبایل‌پسند می‌سازم و در پایان روی سرور اجرا می‌کنم.",
    ),
    "app": (
        "اول صفحه‌ها و جریان کاربر را مشخص می‌کنم، بعد اپ را با {tools} پیاده می‌کنم.",
        "اتصال به سرور، حالت خطا و تست روی گوشی واقعی را هم انجام می‌دهم.",
    ),
    "ai": (
        "اول ورودی و خروجی مورد انتظار را دقیق می‌نویسم، بعد ایجنت را با {tools} می‌سازم.",
        "پاسخ‌ها را با چند نمونه واقعی تست می‌کنم و متن راهنما را کنارش می‌گذارم.",
    ),
    "data": (
        "اول شکل داده و خروجی نهایی را روشن می‌کنم، بعد اسکریپت را با {tools} می‌نویسم.",
        "کنترل خطا و گزارش خلاصه را اضافه می‌کنم تا اجرای بعدی هم ساده باشد.",
    ),
    "fix": (
        "اول خطا را بازتولید می‌کنم و علتش را پیدا می‌کنم، بعد با {tools} اصلاحش می‌کنم.",
        "بعد از اصلاح، همان مسیر را دوباره تست می‌کنم تا برنگردد.",
    ),
    "other": (
        "اول دامنهٔ کار را کوچک و روشن می‌کنم، بعد با {tools} مرحله‌به‌مرحله جلو می‌روم.",
        "هر مرحله را جدا تحویل می‌دهم تا قبل از ادامه با هم هم‌راستا باشیم.",
    ),
}

_DELIVERABLES: dict[str, str] = {
    "bot": "در پایان ربات کارکننده، پنل مدیریت و راهنمای راه‌اندازی را تحویل می‌دهم",
    "site": "در پایان سایت اجراشده، پنل مدیریت و راهنمای راه‌اندازی را تحویل می‌دهم",
    "app": "در پایان فایل نصبی اپ، کد کامل و راهنمای انتشار را تحویل می‌دهم",
    "ai": "در پایان ایجنت کارکننده، نمونه‌های تست و راهنمای استفاده را تحویل می‌دهم",
    "data": "در پایان اسکریپت اجراشده، خروجی نمونه و راهنمای اجرا را تحویل می‌دهم",
    "fix": "در پایان کد اصلاح‌شده و توضیح کوتاه علت خطا را تحویل می‌دهم",
    "other": "در پایان نسخهٔ کارکننده و راهنمای استفاده را تحویل می‌دهم",
}

_CLOSINGS = (
    "اگر سؤالی دربارهٔ جزئیات داری، بپرس؛ بدون عجله.",
    "اگر نکته‌ای را باید روشن کنم، بنویس؛ همین‌جا جواب می‌دهم.",
)

_OPENERS = (
    "«{title}» را خواندم؛ {role} هستم و همین کار را پیشنهاد می‌دهم.",
    "«{title}» را دقیق خواندم؛ من {name}، {role}، برای همین کار پیشنهاد می‌دهم.",
)


@dataclass
class Suggestion:
    amount: int
    days: int
    reason: str


@dataclass
class ProposalDraft:
    text: str
    amount: int
    days: int
    valid_days: int
    escrow_percent: int
    guarantee_percent: int
    reason: str
    site: str = ""
    project_title: str = ""
    project_url: str = ""
    kind: str = "other"
    mismatch: bool = False
    matched: tuple[str, ...] = field(default_factory=tuple)


def compact_money(value: int | None) -> str:
    """«۲٫۴ میلیون» / «۸۵۰ هزار» / «۰» — short, for the reason line."""
    amount = int(value or 0)
    if amount >= 1_000_000:
        millions = amount / 1_000_000
        text = f"{millions:.1f}".rstrip("0").rstrip(".")
        return f"{to_persian_digits(text).replace('.', '٫')} میلیون"
    if amount >= 1_000:
        thousands = amount / 1_000
        text = f"{thousands:.1f}".rstrip("0").rstrip(".")
        return f"{to_persian_digits(text).replace('.', '٫')} هزار"
    return to_persian_digits(str(amount))


def classify(project: Any) -> str:
    title = normalise(str(getattr(project, "title", "") or ""))
    body = normalise(
        " ".join(
            [
                str(getattr(project, "description", "") or "")[:400],
                " ".join(str(s) for s in (getattr(project, "skills", []) or [])),
            ]
        )
    )

    def score(words: Iterable[str]) -> int:
        total = 0
        for word in words:
            needle = normalise(word)
            if not needle:
                continue
            if needle in title:
                total += 3
            elif needle in body:
                total += 1
        return total

    scores = {kind: score(words) for kind, words in _KIND_WORDS.items()}
    best = max(scores, key=lambda key: scores[key])
    return best if scores[best] > 0 else "other"


def _stack_tools(profile: Profile, _kind: str, limit: int = 3) -> list[str]:
    """Only skills and tools this user typed; no craft is assumed."""
    picked: list[str] = []
    for tool in profile.skills_all:
        text = str(tool or "").strip()
        if text and text not in picked:
            picked.append(text)
    return picked[:limit]


def matched_skills(project: Any, profile: Profile) -> tuple[str, ...]:
    """Skills the project asks for that this user really saved.

    Comparison is spelling-normalised text only: no shared craft vocabulary
    decides for the user what he knows. The same word (or a word inside the
    project's skill phrase) must appear in his own saved skill list.
    """
    wanted = [str(s).strip() for s in (getattr(project, "skills", []) or []) if str(s).strip()]
    skills = [str(s).strip() for s in profile.skills_all if str(s).strip()]
    if not skills:
        return ()

    def variants(value: str) -> set[str]:
        key = normalise(value)
        concept = _ALIAS_TO_SKILL.get(key, key)
        return {normalise(item) for item in (concept, *SYNONYMS.get(concept, ())) if normalise(item)}

    # Prefer the site's explicit requirements. When it exposes no skill list,
    # only claim overlap when the user's own skill is actually named in this
    # project's title/description/category; project type alone is not evidence.
    if not wanted:
        title = str(getattr(project, "title", "") or "")
        description = str(getattr(project, "description", "") or "")
        category = str(getattr(project, "category", "") or "")
        haystack = normalise(f"{title}\n{description}\n{category}")
        found = []
        for skill in skills:
            if any(_contains(haystack, term) for term in variants(skill)):
                found.append(skill)
        return tuple(found)

    found: list[str] = []
    for skill in skills:
        skill_terms = variants(skill)
        for need in wanted:
            need_terms = variants(need)
            if any(
                term == needed or (len(term) > 2 and (term in needed or needed in term))
                for term in skill_terms
                for needed in need_terms
            ):
                if skill not in found:
                    found.append(skill)
    return tuple(found)


def suggest_price_and_time(
    project: Any,
    settings: dict[str, Any],
    profile: Profile,
) -> Suggestion:
    """An amount inside the stated range, a delivery time, and one reason line.

    When the project states no budget and this user saved no fallback price,
    the amount stays 0: the writer never invents a price.
    """
    from .plan import ProposalSettings, plan_days

    proposal = ProposalSettings.from_settings(settings.get("proposal") or {})
    budget = getattr(project, "budget", None)
    low = int(getattr(budget, "lower", 0) or 0) if budget and getattr(budget, "is_known", False) else 0
    high = int(getattr(budget, "upper", 0) or 0) if budget and getattr(budget, "is_known", False) else 0
    kind = classify(project)
    days = plan_days(proposal, _KIND_DAYS.get(kind, 10))
    asked_days = re.search(
        r"\d{1,3}", to_persian_digits(str(getattr(project, "employer_deadline", "") or ""))
    )
    if asked_days:
        value = int(asked_days.group(0))
        if 1 <= value <= 120:
            days = value
    if proposal.max_days > 0:
        days = min(days, proposal.max_days)

    if low and high and low == high:
        amount = low
        reason = f"بودجه {compact_money(low)}؛ پیشنهاد {compact_money(amount)} و {to_persian_digits(str(days))} روز"
    elif low and high:
        raw = low + (high - low) * 0.5
        amount = _round_inside(raw, low, high)
        reason = (
            f"بودجه {compact_money(low)} تا {compact_money(high)}؛ "
            f"پیشنهاد {compact_money(amount)} و {to_persian_digits(str(days))} روز"
        )
    elif high:
        amount = _round_inside(int(high * 0.8), 0, high)
        reason = f"بودجه {compact_money(high)}؛ پیشنهاد {compact_money(amount)} و {to_persian_digits(str(days))} روز"
    else:
        amount = int(profile.default_amount or 0)
        if amount > 0:
            reason = f"بودجه اعلام نشده؛ پیشنهاد {compact_money(amount)} و {to_persian_digits(str(days))} روز"
        else:
            reason = f"بودجه اعلام نشده؛ مبلغ را خودت در فرم بگذار و {to_persian_digits(str(days))} روز تحویل"
    amount = max(amount, 0)
    return Suggestion(amount=amount, days=days, reason=reason)


def _round_inside(raw: float, low: int, high: int) -> int:
    from ..pricing.strategy import nice_round

    amount = nice_round(raw, 50_000)
    if low and amount < low:
        amount = low
    if high and amount > high:
        amount = nice_round(int(high), 50_000)
        amount = min(amount, high) if amount > high else amount
    return int(amount)


def _tool_sentence(tools: Iterable[str]) -> str:
    picked = [tool for tool in tools if tool]
    if not picked:
        return "مهارت‌ها و ابزارهای موردنیاز همین پروژه"
    if len(picked) == 1:
        return picked[0]
    return "، ".join(picked[:-1]) + " و " + picked[-1]


def write_draft(
    project: Any,
    profile: Profile,
    suggestion: Suggestion,
    *,
    valid_days: int = 7,
    escrow_percent: int = 0,
    guarantee_percent: int = 0,
    site: str = "",
    variant: int = 0,
) -> ProposalDraft:
    """Build the four-part draft. Raises ``UnsafeTextError`` on contact details."""
    title = str(getattr(project, "title", "") or "این پروژه").strip()
    kind = classify(project)
    matched = matched_skills(project, profile)
    asked = [str(s).strip() for s in (getattr(project, "skills", []) or []) if str(s).strip()]

    if not profile.skills_all:
        text = "اول مهارت‌هات رو ثبت کن؛ بعد پیشنهاد می‌نویسم. از «⚙️ تنظیمات پروفایل» شروع کن."
        return ProposalDraft(
            text=ensure_safe(text),
            amount=suggestion.amount,
            days=suggestion.days,
            valid_days=valid_days,
            escrow_percent=escrow_percent,
            guarantee_percent=guarantee_percent,
            reason="مهارتی ثبت نشده",
            site=site,
            project_title=title,
            project_url=str(getattr(project, "url", "") or ""),
            kind=kind,
            mismatch=True,
        )

    if asked and not matched:
        text = (
            f"این پروژه به {', '.join(asked[:3])} نیاز دارد و در مهارت‌های ثبت‌شدهٔ من نیست؛ "
            "صادقانه در این زمینه پیشنهاد نمی‌دهم."
        )
        return ProposalDraft(
            text=ensure_safe(text),
            amount=suggestion.amount,
            days=suggestion.days,
            valid_days=valid_days,
            escrow_percent=escrow_percent,
            guarantee_percent=guarantee_percent,
            reason=suggestion.reason,
            site=site,
            project_title=title,
            project_url=str(getattr(project, "url", "") or ""),
            kind=kind,
            mismatch=True,
        )

    tools = _stack_tools(profile, kind)
    step_one, step_two = _STEP_TEMPLATES[kind]
    steps = [step_one.format(tools=_tool_sentence(tools)), step_two]
    if profile.intro:
        opener = f"{profile.intro.strip()} «{title}» را خواندم؛ همین کار را پیشنهاد می‌دهم."
    elif profile.role:
        opener = _OPENERS[variant % len(_OPENERS)].format(
            title=title, role=profile.role, name=profile.first_name or "من"
        )
    else:
        opener = f"«{title}» را خواندم؛ بر اساس مهارت‌های ثبت‌شده‌ام می‌توانم روش اجرای کار را پیشنهاد بدهم."
    proof = ""
    for candidate in [profile.proof, *profile.highlights]:
        text = str(candidate or "").strip()
        if text:
            proof = text
            break
    proof_part = f"نمونهٔ واقعی کار من: {proof}. " if proof else ""
    if suggestion.amount > 0:
        price_line = (
            f"{proof_part}{_DELIVERABLES[kind]}؛ مبلغ "
            f"{to_persian_digits(f'{suggestion.amount:,}'.replace(',', '٬'))} "
            f"تومان و تحویل {to_persian_digits(str(suggestion.days))} روزه."
        )
    else:
        price_line = (
            f"{proof_part}{_DELIVERABLES[kind]}؛ تحویل {to_persian_digits(str(suggestion.days))} روزه."
        )
    closing = _CLOSINGS[variant % len(_CLOSINGS)]
    text = "\n".join([opener, *steps, price_line, closing])
    return ProposalDraft(
        text=ensure_safe(text),
        amount=suggestion.amount,
        days=suggestion.days,
        valid_days=valid_days,
        escrow_percent=escrow_percent,
        guarantee_percent=guarantee_percent,
        reason=suggestion.reason,
        site=site,
        project_title=title,
        project_url=str(getattr(project, "url", "") or ""),
        kind=kind,
        matched=matched,
    )


__all__ = [
    "ProposalDraft",
    "Suggestion",
    "classify",
    "compact_money",
    "matched_skills",
    "suggest_price_and_time",
    "write_draft",
]
