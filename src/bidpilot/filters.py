"""Project filtering — cheap, explainable rules that run before any LLM call.

Two questions matter more than any keyword list:

* does the posting state a budget? (otherwise the price is a guess)
* does the posting mention something this user can actually do?

Both are on by default and the skill vocabulary comes from the user's own
profile (``profile.skills_all`` + ``profile.role``), so «طراحی لوگو» or «تدوین ریلز»
never reaches the proposal generator for a developer of another craft.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from .config import FiltersConfig
from .models import Project
from .text import has_any

log = logging.getLogger(__name__)

#: project states that take no new proposal. The name is logged verbatim, so a
#: site that reports its own state (for example a paid-bid site out of tokens)
#: gets ``reason=<state>`` in the log without a code change here.
_UNAVAILABLE_STATES = frozenset({"awarded", "closed", "no_tokens", "already_bid"})

#: role words that are too generic to prove a project matches a skill
_STOPWORDS = {
    "برنامه",
    "نویس",
    "نویسی",
    "برنامه‌نویس",
    "developer",
    "engineer",
    "مهندس",
    "متخصص",
    "کارشناس",
    "فول",
    "استک",
    "full",
    "stack",
    "and",
    "the",
    "با",
    "و",
}

#: Persian equivalents that should also match a saved English tool name
_SKILL_ALIASES: dict[str, tuple[str, ...]] = {
    "flutter": ("فلاتر", "اپلیکیشن موبایل", "اپ موبایل"),
    "react native": ("ری‌اکت نیتیو", "اپلیکیشن موبایل"),
    "unity": ("یونیتی", "بازی"),
    "asp.net": ("ای اس پی", "دات نت", "dotnet", "asp net"),
    "asp.net core": ("asp.net", ".net", "دات نت", "dotnet", "asp net"),
    ".net": ("دات نت", "dotnet"),
    "c#": ("سی شارپ", "c sharp"),
    "wordpress": ("وردپرس",),
    "woocommerce": ("ووکامرس",),
    "laravel": ("لاراول",),
    "python": ("پایتون",),
    "django": ("جنگو",),
    "fastapi": ("فست ای پی آی",),
    "react": ("ری اکت",),
    "node.js": ("نود", "nodejs"),
    "javascript": ("جاوا اسکریپت",),
    "typescript": ("تایپ اسکریپت",),
    "postgresql": ("پستگرس", "postgres"),
    "mysql": ("مای اس کیو ال",),
    "docker": ("داکر",),
    "ui/ux": ("یو آی", "طراحی رابط کاربری", "طراحی ui"),
    "php": ("پی اچ پی",),
    "java": ("جاوا",),
    "android": ("اندروید",),
    "ios": ("آی او اس",),
    "seo": ("سئو",),
}


@dataclass
class FilterDecision:
    allowed: bool
    reason: str = ""
    #: "site_skill_filter" when the site's own filtered list was trusted over the
    #: local skill check (the decision was kept, not rejected, for this reason)
    skill_note: str = ""

    def __bool__(self) -> bool:  # convenience: `if decision:`
        return self.allowed


def normalise_keyword(value: str) -> str:
    text = str(value or "").strip().lower()
    text = text.replace("‌", " ").replace("ي", "ی").replace("ك", "ک")
    return re.sub(r"\s+", " ", text)


_PAREN_GROUP = re.compile(r"[\(（][^\)）]*[\)）]")


def normalise_skill(value: str) -> str:
    """A skill name without its gloss in parentheses: «پایتون (Python)» → «پایتون».

    Sites write one skill in several shapes (Persian + Latin name, ZWNJ, Arabic
    yeh/kaf). Stripping the gloss lets «پایتون (Python)» meet «Python» after the
    profile's own variants are compared too.
    """
    text = _PAREN_GROUP.sub(" ", normalise_keyword(value))
    return re.sub(r"\s+", " ", text).strip(" -،")


def skill_name_variants(value: str) -> list[str]:
    """Every spelling of one skill worth comparing: full, gloss-free, gloss."""
    base = normalise_keyword(value)
    variants: list[str] = []
    candidates = [normalise_skill(value), base]
    candidates.extend(normalise_keyword(inner) for inner in re.findall(r"[\(（]([^\)）]*)[\)）]", base))
    for candidate in candidates:
        if candidate and candidate not in variants:
            variants.append(candidate)
    return variants


_WORD_CHAR = r"[^\W_]"
#: endings a short keyword may carry and still be "the same word" (هکر, هک‌ها, هکی…)
_SHORT_KEYWORD_ENDINGS = r"(?:ها|های|ی|ای|ان|ر|ران|ی‌ها)?"


def has_keyword(text: str, needles: list[str] | tuple[str, ...]) -> bool:
    """Whole-word keyword test for *exclusion* rules.

    A plain substring test makes «هک» match inside «راه‌کار» and rejects harmless projects. A
    keyword must start at a word boundary; short ones (≤3 letters) must also end there, apart from
    common endings. Longer keywords keep matching their inflections (اسکرپ → اسکرپینگ).
    """
    haystack = normalise_keyword(text)
    for needle in needles:
        word = normalise_keyword(needle)
        if not word:
            continue
        tail = _SHORT_KEYWORD_ENDINGS + f"(?!{_WORD_CHAR})" if len(word.replace(" ", "")) <= 3 else ""
        if re.search(rf"(?<!{_WORD_CHAR}){re.escape(word)}{tail}", haystack):
            return True
    return False


def derive_skill_keywords(stack: list[str], role: str = "") -> list[str]:
    """Extract concrete skills from stack items and compound job titles."""
    words: list[str] = []

    def add_keyword(value: str) -> None:
        for cleaned in skill_name_variants(value):
            if not cleaned or len(cleaned) < 2 or cleaned in _STOPWORDS:
                continue
            if cleaned not in words:
                words.append(cleaned)

    for item in stack:
        for chunk in re.split(r"[,،/|+]", str(item or "")):
            add_keyword(chunk)

    # Roles often combine a generic job title with the actual technologies,
    # e.g. "مهندس موبایل و وب". Split conjunctions and strip leading/trailing
    # role words so each saved tool can match project skill tags directly.
    for chunk in re.split(r"[,،/|+]", str(role or "")):
        for part in re.split(r"\s+(?:و|and)\s+", chunk, flags=re.IGNORECASE):
            tokens = normalise_keyword(part).split()
            while tokens and tokens[0] in _STOPWORDS:
                tokens.pop(0)
            while tokens and tokens[-1] in _STOPWORDS:
                tokens.pop()
            add_keyword(" ".join(tokens))

    return words


def _contains_keyword(haystack: str, needle: str) -> bool:
    """Keyword containment with just enough boundary awareness.

    Plain ``in`` matched «java» inside "javascript" (and its Persian alias
    «جاوا» inside «جاوا اسکریپت»), and short Latin skills inside unrelated
    words ("hive" in "archive", "dart" in "standard"). Pure-Latin keywords
    therefore need non-word boundaries (``react`` still matches "react.js",
    while ".net"/"c#"/"node.js" keep substring semantics on purpose).
    """
    if needle == "جاوا":
        haystack = haystack.replace("جاوا اسکریپت", " ")
    if re.fullmatch(r"[a-z0-9](?:[a-z0-9 ]*[a-z0-9])?", needle):
        pattern = rf"(?<![a-z0-9+#.]){re.escape(needle)}(?![a-z0-9+#])"
        return re.search(pattern, haystack) is not None
    return needle in haystack


def _matches(haystack: str, keyword: str) -> bool:
    needle = normalise_keyword(keyword)
    if not needle:
        return False
    if _contains_keyword(haystack, needle):
        return True
    for alias in _SKILL_ALIASES.get(needle, ()):
        if _contains_keyword(haystack, normalise_keyword(alias)):
            return True
    return False


def without_detail_constraints(config: FiltersConfig) -> FiltersConfig:
    """Copy filters for a safe listing-card pass before detail enrichment.

    Marketplace cards may omit budgets, skills, category and full descriptions
    that are available on the project detail page. Defer filters that depend on
    those fields until enrichment; retain explicit negative/exclusion rules.
    The full original filter is always applied afterwards.
    """
    return config.model_copy(
        update={
            "require_budget": False,
            "min_budget": None,
            "max_budget": None,
            "skip_negotiable": False,
            "require_skill_match": False,
            "include_keywords": [],
            "categories_allow": [],
        }
    )


class ProjectFilter:
    def __init__(
        self,
        config: FiltersConfig,
        *,
        profile_skills: list[str] | None = None,
        profile_role: str = "",
    ) -> None:
        self.config = config
        configured = [normalise_keyword(k) for k in (config.skill_keywords or []) if str(k).strip()]
        self.skill_keywords = configured or derive_skill_keywords(profile_skills or [], profile_role)

    # ------------------------------------------------------------------ rules
    def evaluate(
        self,
        project: Project,
        *,
        listing_stage: bool = False,
        defer_budget: bool = False,
        trust_site_skill_filter: bool = False,
    ) -> FilterDecision:
        """Apply the rules; ``defer_budget`` relaxes only the unknown-budget rule.

        ``defer_budget=True`` is for flows that never submit anything for real
        (🧪 preview / dry-run): a project whose page simply never prints a
        budget still deserves a proposal with the pricing fallback, so the
        safety-proof cycle can complete on sites like Ponisha. Live bidding
        always keeps ``require_budget`` — a guessed price must never be sent.
        """
        cfg = self.config
        raw = project.raw or {}

        # A project whose detail page says the employer already chose a proposal
        # (or whose bidding window is over) takes no new bid. Skip it before any
        # proposal generation, exactly like every other skip reason.
        availability = str(raw.get("proposal_availability") or "").strip().lower()
        if availability in _UNAVAILABLE_STATES:
            log.info(
                "[MARKET][AVAILABILITY] source=%s id=%s reason=%s",
                project.source,
                project.external_id,
                availability,
            )
            return FilterDecision(
                False,
                str(raw.get("proposal_availability_reason") or "") or "این پروژه پیشنهاد تازه نمی‌پذیرد.",
            )

        # AI page-text extraction can assign a neighboring project's title,
        # description, skills or category to this URL. Do not use any of those
        # page-wide fields for early exclusion; the site-specific detail parser
        # will replace them before the unchanged final filter runs.
        untrusted_ai_page = raw.get("discovered_by") == "ai" and raw.get("description_source") == "page_text"
        title = project.title
        description = project.description
        skills = project.skills
        category = project.category
        if listing_stage and untrusted_ai_page:
            title = ""
            description = ""
            skills = []
            category = ""

        if not listing_stage and raw.get("detail_scope_required") and not raw.get("detail_scope_found"):
            return FilterDecision(
                False,
                "محدودهٔ همین پروژه در صفحهٔ جزئیات تأیید نشد؛ برای جلوگیری از استفاده از اطلاعات پروژه‌های کناری رد شد.",
            )

        # Skills are written in several shapes («پایتون (Python)», «Python»,
        # «داده کاوی»). Compare every variant so neither side has to match the
        # other's exact spelling.
        skill_text = " ".join(variant for skill in skills for variant in skill_name_variants(str(skill)))
        haystack = normalise_keyword(f"{title}\n{description}\n{skill_text}\n{category or ''}")

        if cfg.include_keywords and not has_any(haystack, cfg.include_keywords):
            return FilterDecision(False, "هیچ‌کدام از کلیدواژه‌های مورد علاقه در پروژه نیست.")

        if cfg.exclude_keywords and has_keyword(haystack, cfg.exclude_keywords):
            matched = [kw for kw in cfg.exclude_keywords if has_keyword(haystack, [kw])]
            return FilterDecision(False, f"کلیدواژه‌ی ممنوعه پیدا شد: {'، '.join(matched[:3])}")

        if cfg.categories_allow:
            if not project.category or not has_any(project.category, cfg.categories_allow):
                return FilterDecision(False, f"دسته‌بندی {project.category or 'نامشخص'} در لیست مجاز نیست.")

        budget = project.budget
        known = bool(budget and budget.is_known)

        if cfg.require_budget and not known and not defer_budget:
            return FilterDecision(False, "بودجه‌ی پروژه اعلام نشده است؛ بدون بودجه قیمت‌گذاری نمی‌کنم.")

        if known:
            assert budget is not None
            low = budget.lower or 0
            high = budget.upper or low
            if cfg.min_budget is not None and high < cfg.min_budget:
                return FilterDecision(False, "بودجه‌ی پروژه از حداقل تعیین‌شده کمتر است.")
            if cfg.max_budget is not None and low > cfg.max_budget:
                return FilterDecision(False, "بودجه‌ی پروژه از حداکثر تعیین‌شده بیشتر است.")
            if cfg.skip_negotiable and budget.negotiable:
                return FilterDecision(False, "بودجه توافقی است و رد کردن توافقی فعال شده.")

        skill_note = ""
        if cfg.require_skill_match:
            if trust_site_skill_filter:
                # The list came from the site's own skills filter for this
                # same profile. The site is the authority: never drop the
                # projects it picked.
                skill_note = "site_skill_filter"
            elif not self.skill_keywords:
                return FilterDecision(
                    False,
                    "فهرست مهارت‌های پروفایل خالی است؛ در /profile مهارت‌ها را کامل کن.",
                )
            elif not any(_matches(haystack, keyword) for keyword in self.skill_keywords):
                return FilterDecision(
                    False,
                    "هیچ‌کدام از مهارت‌های پروفایل در این پروژه دیده نشد.",
                )

        return FilterDecision(True, skill_note=skill_note)

    def match_skill(self, project: Project) -> tuple[bool, str, str]:
        """Diagnostic for the log: ``(matched, profile_skill, project_skill)``.

        Uses the same names and normalisation as :meth:`evaluate`, but reports
        which two skill names were compared instead of only yes/no.
        """
        for keyword in self.skill_keywords:
            for skill in project.skills:
                candidate = normalise_keyword(" ".join(skill_name_variants(str(skill))))
                if candidate and _matches(candidate, keyword):
                    return True, keyword, str(skill)
        return False, "", str(project.skills[0]) if project.skills else ""

    # ------------------------------------------------------------------ view
    def describe_keywords(self, limit: int = 12) -> str:
        if not self.skill_keywords:
            return "—"
        head = "، ".join(self.skill_keywords[:limit])
        extra = len(self.skill_keywords) - limit
        return head + (f" و {extra} مورد دیگر" if extra > 0 else "")
