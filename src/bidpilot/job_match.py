"""Match a job ad against the skills the user already stored in BidPilot.

One shared module: no site folder has its own matching. The text is lightly
normalised (ی/ك, ZWNJ, Arabic digits, punctuation) and a small synonym table
knows the common Persian/English pairs («پایتون» with Python).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .sources.jobs_api import JobPosting

#: Persian/Arabic letters that look different but mean the same
_LETTERS = str.maketrans(
    {
        "ي": "ی",
        "ك": "ک",
        "ة": "ه",
        "ۀ": "ه",
        "أ": "ا",
        "إ": "ا",
        "آ": "ا",
        "ٱ": "ا",
        "ؤ": "و",
        "ئ": "ی",
    }
)
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_PUNCT = re.compile(r"[^\w+#.]+", re.UNICODE)

#: one concept, several spellings. Matching adds no skill the user did not save.
SYNONYMS: dict[str, tuple[str, ...]] = {
    "python": ("پایتون", "py"),
    "javascript": ("جاوااسکریپت", "جاوا اسکریپت", "js", "es6"),
    "typescript": ("تایپ اسکریپت", "ts"),
    "react": ("ریکت", "ری اکت", "reactjs", "react.js"),
    "next.js": ("نکست", "nextjs", "next js"),
    "node.js": ("نود", "نود جی اس", "nodejs", "node js"),
    "vue": ("ویو", "vuejs"),
    "django": ("جنگو",),
    "flask": ("فلاسک",),
    "fastapi": ("فست ای پی آی", "فست‌ای‌پی‌آی"),
    "laravel": ("لاراول",),
    "php": ("پی اچ پی",),
    "java": ("جاوا",),
    "kotlin": ("کاتلین",),
    "swift": ("سوئیفت",),
    "flutter": ("فلاتر",),
    "android": ("اندروید",),
    "ios": ("آی او اس", "آی‌او‌اس"),
    "docker": ("داکر",),
    "kubernetes": ("کوبرنتیز", "k8s"),
    "git": ("گیت",),
    "sql": ("اس کیو ال",),
    "postgresql": ("پستگرس", "پستگرس‌کیول", "postgres"),
    "mysql": ("مای اس کیو ال",),
    "mongodb": ("مونگو", "مونگو دی بی"),
    "redis": ("ردیس",),
    "rabbitmq": ("ربیت ام کیو",),
    "linux": ("لینوکس",),
    "aws": ("آمازون وب سرویس", "ای دبلیو اس"),
    "seo": ("سئو",),
    "wordpress": ("وردپرس",),
    "telegram bot": ("ربات تلگرام", "تلگرام بات"),
    "api": ("ای پی آی",),
    "rest": ("رست",),
    "machine learning": ("یادگیری ماشین", "ماشین لرنینگ"),
    "deep learning": ("یادگیری عمیق", "دیپ لرنینگ"),
    "data science": ("علم داده", "دیتا ساینس"),
    "ui/ux": ("یو آی یو ایکس", "طراحی رابط کاربری"),
    "figma": ("فیگما",),
    "c#": ("سی شارپ", "csharp"),
    ".net": ("دات نت", "dotnet", "asp.net"),
}


def normalise(value: Any) -> str:
    """Lowercase, unify letters/digits, drop punctuation, collapse spaces."""
    text = str(value or "").translate(_LETTERS).translate(_DIGITS).casefold()
    text = text.replace("\u200c", " ").replace("\u200f", " ").replace("\u200e", " ")
    text = _PUNCT.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


#: reverse map: alias -> the concept used in the matched-skills output
_ALIAS_TO_SKILL: dict[str, str] = {}
for _skill, _aliases in SYNONYMS.items():
    _ALIAS_TO_SKILL[normalise(_skill)] = _skill
    for _alias in _aliases:
        _ALIAS_TO_SKILL[normalise(_alias)] = _skill


def _contains(text: str, phrase: str) -> bool:
    if not phrase:
        return False
    return re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text) is not None


@dataclass(frozen=True)
class JobMatch:
    job: JobPosting
    score: int
    matched: tuple[str, ...]


def match_job(job: JobPosting, skills: Iterable[str]) -> JobMatch:
    """Score 0..100 plus the skills that really appear in the ad."""
    wanted = [str(s).strip() for s in skills if str(s).strip()]
    if not wanted:
        return JobMatch(job, 0, ())
    title = normalise(job.title)
    body = normalise(f"{job.title} {job.skills}")
    per_skill = 100.0 / len(wanted)
    total = 0.0
    matched: list[str] = []
    for raw in wanted:
        key = normalise(raw)
        concept = _ALIAS_TO_SKILL.get(key, key)
        aliases = {normalise(alias) for alias in (concept, *SYNONYMS.get(concept, ()))}
        in_title = any(_contains(title, alias) for alias in aliases)
        in_body = in_title or any(_contains(body, alias) for alias in aliases)
        if not in_body:
            continue
        matched.append(concept if concept in SYNONYMS else raw)
        total += per_skill * (1.0 if in_title else 0.6)
    return JobMatch(job, min(100, round(total)), tuple(dict.fromkeys(matched)))


def match_jobs(jobs: Iterable[JobPosting], skills: Iterable[str]) -> list[JobMatch]:
    """Best match first; equal scores keep the site's own order."""
    return sorted((match_job(job, skills) for job in jobs), key=lambda item: item.score, reverse=True)


def skills_for_user(
    store: Any, chat_id: str | int | None = None, *, defaults: Iterable[str] = ()
) -> list[str]:
    """Only this user's saved skills. ``defaults`` is never a person's profile."""
    _ = defaults
    if chat_id is None:
        return []
    values: list[str] = []

    def _add(items: Any) -> None:
        if isinstance(items, str):
            items = re.split(r"[,\n،]", items)
        for item in items or []:
            text = str(item).strip()
            if text:
                values.append(text)

    try:
        from .per_user import get_user

        _add(get_user(store, chat_id, "profile.skills"))
        _add(get_user(store, chat_id, "profile.stack"))
    except Exception:  # noqa: BLE001
        pass
    seen: set[str] = set()
    unique: list[str] = []
    for value in values:
        key = normalise(value)
        if key and key not in seen:
            seen.add(key)
            unique.append(value)
    return unique


__all__ = [
    "SYNONYMS",
    "JobMatch",
    "match_job",
    "match_jobs",
    "normalise",
    "skills_for_user",
]
