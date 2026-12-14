"""Proposal generation: LLM first, deterministic template as fallback, validated always."""

from __future__ import annotations

import asyncio
import copy
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from ..config import AppConfig, LLMConfig, Profile, ProposalConfig
from ..identity import canonical_signature, enforce_identity, identity_issues
from ..llm_providers import LLMProvider, build_client, resolve_chain
from ..models import Project, Proposal
from ..pricing.budget import format_toman
from ..text import count_emoji, persian_ratio, to_ascii_digits, to_persian_digits
from .llm_client import LLMClient, LLMError, LLMResponse
from .playbook import insights_for
from .prompts import REPAIR_PROMPT, build_prompts

log = logging.getLogger(__name__)

_TEMPLATE_DIR = Path(__file__).with_name("templates")
_MARKDOWN_MARKERS = ("**", "##", "```", "<b>", "<br>")
_SALAM = ("سلام", "وقت بخیر", "درود")
#: Output budget for one proposal. Reasoning models (openrouter/free and other
#: ``gpt-oss``/``qwen3``-style models) spend the budget on hidden thinking, so
#: the old 900 -> 1800 ladder came back empty with ``finish_reason=length``.
_MIN_OUTPUT_TOKENS = 2_400
_MAX_OUTPUT_TOKENS = 6_000
#: One refusal phrase shared by every provider, so a failed repair is not looped.
_BANNED_ISSUE = "متن پیشنهاد اطلاعات تماس دارد"
#: A short/truncated answer is retried once with this firm, short system prompt
#: and the SAME output budget — a bigger ceiling only wastes a call.
_FIRM_SYSTEM = """فقط متن پیشنهاد فارسی را بنویس؛ بدون مقدمه، بدون تیتر و بدون توضیح.
- با «سلام و وقت بخیر» شروع کن و با امضای دقیق پروفایل تمام کن.
- متن باید بین {min_chars} و {max_chars} نویسه باشد.
- قیمت و زمان تحویل را دقیقاً همان‌طور که داده شده بنویس.
- همه‌ی قواعد سخت سایت را رعایت کن.
- نام برنامه‌نویس را دقیقاً همان‌طور که در پروفایل آمده بنویس."""
_EMPTY_OUTPUT_MESSAGE = (
    "مدل زبانی بعد از بالا بردن سقف خروجی هم پاسخ خالی داد (finish_reason=length). "
    "پیشنهاد قالبی ساخته نشد؛ مدل یا کلید دیگری انتخاب کن یا مدل را عوض کن."
)


class ProposalError(RuntimeError):
    pass


_NUMBER_RUN = re.compile(r"\d[\d,٬،.\s]*\d|\d")
_SCALED = re.compile(r"(\d+(?:\.\d+)?)\s*(میلیون|هزار)")
_CURRENCY = re.compile(r"توم[ا]?ن|تومن")


def mentions_amount(text: str, amount: int) -> bool:
    """Does the bid actually state this price — in *any* digit/separator style?

    Models happily write «۱٬۵۰۰٬۰۰۰», «۱,۵۰۰,۰۰۰» or «۱.۵ میلیون». Comparing
    against one string made good proposals fail validation and fall back to a
    template, which looked like "the AI ignored the price".
    """
    ascii_text = to_ascii_digits(text or "").replace("٫", ".").replace("٬", ",")
    for match in _NUMBER_RUN.finditer(ascii_text):
        digits = re.sub(r"\D", "", match.group())
        if digits and int(digits) == amount:
            return True
    for match in _SCALED.finditer(ascii_text):
        value = float(match.group(1))
        scale = 1_000_000 if match.group(2) == "میلیون" else 1_000
        if abs(value * scale - amount) < max(1.0, amount * 0.005):
            return True
    return False


def mentions_currency(text: str) -> bool:
    return bool(_CURRENCY.search(to_ascii_digits(text or "")))


@dataclass
class ValidationReport:
    issues: list[str]

    @property
    def ok(self) -> bool:
        return not self.issues


#: Phrases that betray an LLM *refusal* instead of a proposal. Production
#: incident: for a "game cheat" project the model answered with an ethics
#: refusal that passed repair + validation and was one request away from
#: being submitted to the employer. Refusals are never repaired and never
#: template-fallback-ed — the project itself is skipped.
REFUSAL_MARKERS = (
    "نمی‌توانم همکاری",
    "نمی‌توانم در این پروژه",
    "نمی‌توانم پیشنهاد",
    "نمی‌توانم کمکی",
    "نمی‌توانم انجام",
    "نمی‌تونم همکاری",
    "امکان همکاری در این پروژه",
    "مخالف اخلاقیات",
    "مخالف قوانین بازی",
    "برخلاف قوانین",
    "برخلاف اخلاقیات",
    "نمی‌تواند در این پروژه",
    "i can't help",
    "i cannot help",
    "i can't assist",
    "i cannot assist",
    "against my guidelines",
    "against the game's rules",
)


def looks_like_refusal(text: str) -> bool:
    """True when the text contains an LLM refusal marker."""
    folded = (text or "").casefold().replace("‌", " ").replace("ـ", "")
    return any(marker.casefold().replace("‌", " ") in folded for marker in REFUSAL_MARKERS)


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def sanitize_llm_text(text: str) -> str:
    """Remove model artefacts that are never part of a proposal (saves a slow repair round-trip).

    Reasoning models sometimes leak ``<think>`` blocks and nearly all chat models
    sprinkle markdown (**bold**, # headings, `code`) that the bid form shows literally.
    """
    cleaned = _THINK_BLOCK_RE.sub("", text or "")
    cleaned = re.sub(r"</?think>", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace("**", "").replace("`", "")
    cleaned = re.sub(r"(?m)^[ \t]{0,3}#{1,6}[ \t]*", "", cleaned)
    return cleaned.strip()


def validate_proposal(
    text: str,
    config: ProposalConfig,
    amount: int | None = None,
    *,
    strict_length: bool = True,
    hide_price: bool = False,
    profile: Profile | None = None,
) -> ValidationReport:
    issues: list[str] = []
    stripped = (text or "").strip()

    if not stripped:
        return ValidationReport(["متن خالی است."])
    if looks_like_refusal(stripped):
        return ValidationReport(["خروجی مدل ردّ همکاری (refusal) است، نه متن پیشنهاد؛ نباید ارسال شود."])
    if not stripped.startswith(_SALAM):
        issues.append("متن باید با سلام/وقت بخیر شروع شود.")
    if profile is not None:
        # identity lock: the name must be the stored one, character for character
        issues.extend(identity_issues(stripped, profile))
    if strict_length and len(stripped) < config.min_chars:
        issues.append(f"متن خیلی کوتاه است ({len(stripped)} < {config.min_chars}).")
    if len(stripped) > config.max_chars:
        issues.append(f"متن خیلی بلند است ({len(stripped)} > {config.max_chars}).")
    if persian_ratio(stripped) < 0.55:
        issues.append("نسبت فارسی متن کم است؛ متن باید فارسی روان باشد.")
    if count_emoji(stripped) > config.max_emoji:
        issues.append(f"ایموجی زیاد است (حداکثر {config.max_emoji}).")
    for marker in _MARKDOWN_MARKERS:
        if marker in stripped:
            issues.append(f"مارک‌داون/HTML مجاز نیست ({marker}).")
    for phrase in config.banned_phrases:
        if phrase and phrase in stripped:
            issues.append(f"عبارت ممنوعه استفاده شده: {phrase}")
    if not hide_price:
        if amount is not None and not mentions_amount(stripped, amount):
            issues.append(f"قیمت پیشنهادی ({amount:,}) در متن ذکر نشده است.")
        if not mentions_currency(stripped):
            issues.append("واحد قیمت (تومان) در متن نیامده است.")
    else:
        # hide_price_in_text: price must NOT be in text? spec says "نیازی نیست قیمت را در متن بنویسی"
        # We don't enforce absence, just don't require presence.  But we can warn if price leaked?
        pass
    return ValidationReport(issues)


class ProposalGenerator:
    def __init__(
        self,
        config: AppConfig,
        *,
        llm: LLMClient | None = None,
        llm_api_key: str | None = None,
        llm_keys: dict[str, str] | None = None,
    ) -> None:
        self.app = config
        self.settings: ProposalConfig = config.proposal
        self.profile: Profile = config.profile
        self.llm_config: LLMConfig = config.llm
        self._llm = llm
        self._llm_api_key = llm_api_key
        self._llm_keys = dict(llm_keys or {})
        self._clients: dict[str, LLMClient] = {}
        #: several marketplaces share one user's key: cap the simultaneous model calls
        #: (the provider's requests-per-minute limit is per key, not per site)
        self._llm_gate = asyncio.Semaphore(max(1, int(getattr(config.llm, "max_concurrency", 2) or 2)))
        #: why the last LLM attempt failed (empty when it worked or was not used)
        self.last_llm_error: str = ""
        #: True when a provider ran out of output budget and answered empty
        self.output_budget_exhausted: bool = False
        self._env = Environment(
            loader=FileSystemLoader(str(_TEMPLATE_DIR)),
            autoescape=select_autoescape(enabled_extensions=()),
            undefined=StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
        )

    def fork(self) -> ProposalGenerator:
        """A view for one marketplace run: shares clients and the concurrency gate,
        but has its own ``last_llm_error`` so simultaneous sites cannot overwrite
        each other's diagnostics."""
        clone = copy.copy(self)
        clone.last_llm_error = ""
        clone.output_budget_exhausted = False
        return clone

    # ------------------------------------------------------------------ llm
    @property
    def providers(self) -> list[LLMProvider]:
        """Primary free provider first, then the configured fallbacks (keys only)."""
        if self._llm is not None:
            return [
                LLMProvider(
                    id="injected",
                    base_url=self.llm_config.base_url,
                    model=self.llm_config.model,
                )
            ]
        return resolve_chain(self.llm_config, self._llm_keys, self._llm_api_key)

    @property
    def llm_ready(self) -> bool:
        return bool(self.llm_config.enabled and self.providers)

    def _clients_ready(self) -> list[tuple[LLMProvider, LLMClient]]:
        if self._llm is not None:
            return [(self.providers[0], self._llm)]
        ready: list[tuple[LLMProvider, LLMClient]] = []
        for provider in self.providers:
            client = self._clients.get(provider.id)
            if client is None:
                client = build_client(provider, self.llm_config)
                self._clients[provider.id] = client
            ready.append((provider, client))
        return ready

    async def aclose(self) -> None:
        for client in self._clients.values():
            await client.aclose()
        self._clients.clear()
        if self._llm is not None:
            await self._llm.aclose()

    # --------------------------------------------------------------- public
    async def generate(
        self,
        project: Project,
        amount: int,
        delivery_days: int | None = None,
        *,
        force_template: bool = False,
        hide_price: bool | None = None,
    ) -> Proposal:
        self.last_llm_error = ""
        self.output_budget_exhausted = False
        # hide_price_in_text per-user flag — if not passed, read from app pricing
        if hide_price is None:
            try:
                hide_price = bool(self.app.pricing.get("hide_price_in_text"))
            except Exception:
                hide_price = False
        if not force_template:
            if not self.llm_ready:
                if self.llm_config.enabled:
                    self.last_llm_error = "برای هوش مصنوعی کلید یا مدلی تنظیم نشده است."
            else:
                try:
                    return await self._generate_with_llm(
                        project, amount, delivery_days, hide_price=hide_price
                    )
                except LLMError as exc:
                    self.last_llm_error = str(exc)
                    if getattr(exc, "output_budget", False):
                        # An empty answer caused by the output limit is not a
                        # content problem: say so instead of quietly writing a
                        # template proposal that looks like the model's work.
                        log.error("LLM ran out of output budget: %s", exc)
                        self.output_budget_exhausted = True
                        raise ProposalError(_EMPTY_OUTPUT_MESSAGE) from exc
                    log.warning("LLM generation failed (%s); falling back", exc)
                    if self.settings.on_generation_failure == "skip":
                        raise ProposalError(f"تولید پیشنهاد با LLM ناموفق بود: {exc}") from exc
        return self.generate_from_template(project, amount, delivery_days, hide_price=hide_price)

    async def _generate_with_llm(
        self, project: Project, amount: int, delivery_days: int | None, hide_price: bool = False
    ) -> Proposal:
        """Try the free providers in order; the first valid text wins."""
        rules = self._project_rules(project)
        system, user = build_prompts(
            project,
            self.profile,
            self.settings,
            amount,
            delivery_days,
            hide_price=hide_price,
            extra_rules=str(rules.get("prompt_rules") or ""),
        )
        failures: list[str] = []
        for provider, client in self._clients_ready():
            try:
                response = await self._complete_proposal(client, system, user)
            except LLMError as exc:
                log.warning("Provider %s failed: %s", provider.id, exc)
                failures.append(f"{provider.id}: {exc}")
                if getattr(exc, "output_budget", False):
                    self.output_budget_exhausted = True
                continue

            raw = sanitize_llm_text(response.text)
            if looks_like_refusal(raw):
                # A refusal must never cost a retry or become a template bid.
                log.error(
                    "[PROPOSAL][REFUSAL] provider=%s project=%r skipped",
                    provider.id,
                    project.title[:70],
                )
                raise ProposalError(
                    "مدل زبانی از همکاری روی این پروژه خودداری کرد (refusal)؛ پروژه رد می‌شود."
                )
            if getattr(response, "truncated", False) or len(raw.strip()) < self._min_useful_chars(rules):
                # An answer cut by the output limit, or far too short, is
                # unusable. Retry exactly once with a shorter, firmer prompt and
                # the SAME token budget: a bigger ceiling only wastes a call.
                log.info(
                    "[PROPOSAL][RETRY] provider=%s reason=%s chars=%s truncated=%s retries=1",
                    provider.id,
                    "truncated" if getattr(response, "truncated", False) else "too_short",
                    len(raw.strip()),
                    bool(getattr(response, "truncated", False)),
                )
                response = await self._retry_with_firm_prompt(client, user, rules)
                raw = sanitize_llm_text(response.text)
                if getattr(response, "truncated", False) or len(raw.strip()) < self._min_useful_chars(rules):
                    raise ProposalError(
                        f"پاسخ مدل ({len(raw.strip())} نویسه) از حداقل "
                        f"{self._min_useful_chars(rules)} نویسه کوتاه‌تر یا ناقص است؛ پروژه رد می‌شود."
                    )
            # The name is never the model's to write: force the introduction
            # and signature to the exact stored name. The site's own banned
            # fragments are removed before validation.
            text = self._clean_output(raw, rules)
            # Auto-trim if only problem is length (saves a repair-pass roundtrip and TPM)
            if len(text.strip()) > self.settings.max_chars:
                trimmed = text.strip()
                limit = int(self.settings.max_chars)
                if len(trimmed) > limit:
                    cut = trimmed[:limit]
                    for sep in ("\n\n", "\n", "۔", ".", "!", "؟", "?"):
                        idx = cut.rfind(sep)
                        if idx > limit * 0.6:
                            trimmed = cut[: idx + len(sep)].strip()
                            break
                    else:
                        trimmed = cut.rstrip()
                    if len(trimmed) >= self.settings.min_chars:
                        text = trimmed
            report = self._validate(text, amount, hide_price, rules)
            if not report.ok and len(text) < 60:
                # Garbage (a stray word, leaked reasoning): a repair call on a slow free model
                # costs a minute and rarely works. Go straight to the next provider.
                log.info(
                    "Provider %s returned an unusable %d-char answer; trying the next one",
                    provider.id,
                    len(text),
                )
                failures.append(f"{provider.id}: پاسخ نامعتبر/خیلی کوتاه ({len(text)} نویسه)")
                continue
            if not report.ok:
                log.info(
                    "Proposal validation issues from %s: %s — asking for a repair pass",
                    provider.id,
                    report.issues,
                )
                try:
                    repair = REPAIR_PROMPT.format(issues="؛ ".join(report.issues), text=text)
                    fixed = await self._complete_proposal(client, system, repair)
                    fixed_text = self._clean_output(fixed.text, rules)
                    if self._validate(fixed_text, amount, hide_price, rules).ok:
                        text = fixed_text
                        response = fixed
                except LLMError as exc:
                    log.warning("Repair pass failed (%s): %s", provider.id, exc)

            final_report = self._validate(text, amount, hide_price, rules)
            if final_report.ok:
                return Proposal(
                    text=text,
                    generated_by=f"llm:{response.model or provider.model}",
                    latency_ms=response.latency_ms,
                    usage=response.usage,
                )
            if any(issue.startswith(_BANNED_ISSUE) for issue in final_report.issues):
                # The single repair pass failed: skip this project with the
                # reason instead of looping or sending a banned text.
                raise ProposalError(
                    "متن پیشنهاد بعد از یک بار اصلاح همچنان مورد ممنوع دارد؛ پروژه با همین دلیل رد می‌شود."
                )
            failures.append(f"{provider.id}: " + "؛ ".join(final_report.issues))

        detail = "؛ ".join(failures) if failures else "هیچ ارائه‌دهنده‌ای تنظیم نشده است."
        error = LLMError(f"تولید متن با مدل زبانی ناموفق بود — {detail}")
        # Keep the reason visible to generate(), so an empty truncated answer is
        # reported instead of being replaced by a template proposal.
        error.output_budget = self.output_budget_exhausted  # type: ignore[attr-defined]
        raise error

    @staticmethod
    def _project_rules(project: Project) -> dict:
        """Site-supplied text rules, stamped on the project by the source."""
        raw = getattr(project, "raw", None) or {}
        rules = raw.get("proposal_rules") if isinstance(raw, dict) else None
        return dict(rules) if isinstance(rules, dict) else {}

    async def _complete_proposal(self, client: LLMClient, system: str, user: str) -> LLMResponse:
        """One proposal call — with a real output budget for reasoning models.

        A short or truncated answer is retried by the caller with a firmer,
        shorter prompt and the same budget, so this method never doubles the
        token ceiling on its own.
        """
        return await self._call(client, system, user, self._output_budget())

    def _output_budget(self) -> int:
        configured = int(self.llm_config.max_tokens or 0)
        return min(max(configured, _MIN_OUTPUT_TOKENS), _MAX_OUTPUT_TOKENS)

    def _min_useful_chars(self, rules: dict | None = None) -> int:
        """A proposal shorter than this cannot be a real proposal."""
        site_min = int((rules or {}).get("min_answer_chars") or 0)
        return max(120, int(self.settings.min_chars or 0), site_min)

    @staticmethod
    def _strip_banned(text: str, rules: dict | None) -> str:
        """Remove the site's banned fragments (URLs, phones…) and tidy the gaps."""
        value = text
        for pattern in (rules or {}).get("strip") or []:
            try:
                value = re.sub(str(pattern), " ", value, flags=re.IGNORECASE)
            except re.error:
                continue
        if value == text:
            return text
        value = re.sub(r"[ \t]{2,}", " ", value)
        value = re.sub(r" ?\n ?", "\n", value)
        return re.sub(r"\n{3,}", "\n\n", value).strip()

    def _clean_output(self, text: str, rules: dict | None = None) -> str:
        """Sanitize, lock the identity, then remove the site's banned fragments."""
        value = enforce_identity(sanitize_llm_text(text), self.profile)
        for pattern in (rules or {}).get("strip") or []:
            try:
                value = re.sub(str(pattern), " ", value, flags=re.IGNORECASE)
            except re.error:
                continue
        value = re.sub(r"[ \t]{2,}", " ", value)
        value = re.sub(r" ?\n ?", "\n", value)
        return value.strip()

    def _validate(
        self, text: str, amount: int, hide_price: bool, rules: dict | None = None
    ) -> ValidationReport:
        """Normal validation plus the site's own banned patterns."""
        report = validate_proposal(text, self.settings, amount, hide_price=hide_price, profile=self.profile)
        for entry in (rules or {}).get("banned") or []:
            try:
                name, pattern = str(entry[0]), str(entry[1])
            except (TypeError, IndexError):
                continue
            try:
                found = re.search(pattern, text, re.IGNORECASE)
            except re.error:
                found = None
            if found:
                report.issues.insert(
                    0,
                    f"{_BANNED_ISSUE} ({name})؛ سایت این را ممنوع کرده و ریسک بن دارد.",
                )
                break
        return report

    async def _retry_with_firm_prompt(
        self, client: LLMClient, user: str, rules: dict | None = None
    ) -> LLMResponse:
        """The single retry for an empty/short answer: firmer prompt, same budget."""
        firm = _FIRM_SYSTEM.format(
            min_chars=self._min_useful_chars(rules), max_chars=int(self.settings.max_chars or 0)
        )
        extra = str((rules or {}).get("prompt_rules") or "").strip()
        if extra:
            firm += "\n" + extra
        return await self._call(client, firm, user, self._output_budget())

    async def _call(self, client: LLMClient, system: str, user: str, budget: int) -> LLMResponse:
        async with self._llm_gate:
            try:
                return await client.complete(system, user, max_tokens=budget)
            except TypeError:  # a minimal client (tests, older wrappers) has no such kwarg
                return await client.complete(system, user)

    def generate_from_template(
        self, project: Project, amount: int, delivery_days: int | None, hide_price: bool = False
    ) -> Proposal:
        """Render the longest template that fits ``proposal.max_chars``.

        The price sentence and the signature are *never* cut: they are what makes
        a bid valid. When the full template does not fit we fall back to the
        compact one, and only then drop extra bullet points. (Truncating the
        rendered text used to remove the closing paragraph entirely, so every
        template bid failed validation with "قیمت پیشنهادی … ذکر نشده است".)
        """
        insights = insights_for(project, limit=3)
        challenges = "\n".join(f"• {challenge}؛ راه‌حل: {solution}" for challenge, solution in insights)
        first_point, first_solution = (
            insights[0]
            if insights
            else (
                "شفاف بودن دامنه‌ی کار",
                "تحویل مرحله‌ای با بازبینی در هر مرحله",
            )
        )

        relevance_bits: list[str] = []
        if project.skills:
            overlap = [
                s for s in project.skills if any(s.lower() in t.lower() for t in self.profile.skills_all)
            ]
            if overlap:
                relevance_bits.append(
                    f"با ابزارهای مورد نیاز این پروژه ({'، '.join(overlap[:3])}) کار کرده‌ام"
                )
        if not relevance_bits:
            # Never imply matching past experience unless the profile supports it.
            relevance_bits.append("راهکار را بر اساس نیازها و محدودیت‌های اعلام‌شده‌ی همین پروژه تنظیم می‌کنم")
        relevance = "، و ".join(relevance_bits) + "."

        context = {
            "greeting": self.settings.greeting or "سلام و وقت بخیر",
            "profile": self.profile,
            "project": project,
            "hide_price": hide_price,
            "years_fa": to_persian_digits(str(self.profile.years_experience)),
            "relevance": relevance,
            "challenges": challenges,
            "first_point": first_point,
            "first_solution": first_solution,
            "amount_fa": to_persian_digits(f"{amount:,}"),
            "delivery_fa": to_persian_digits(f"{delivery_days} روز") if delivery_days else "توافقی",
            "budget_fa": to_persian_digits(project.budget.as_text()) if project.budget else "توافقی",
            "signature": canonical_signature(self.profile),
        }

        limit = int(self.settings.max_chars)
        # The signature carries the profile's portfolio URL; sites that ban contact
        # details (Ponisha) must not receive it in the template fallback either.
        rules = self._project_rules(project)
        full_text = self._strip_banned(
            self._tidy(self._env.get_template("default_fa.j2").render(**context)), rules
        )
        compact_text = self._strip_banned(
            self._tidy(self._env.get_template("compact_fa.j2").render(**context)), rules
        )

        # 1) the full text, 2) the same text with extra bullets removed (the
        # price paragraph and the signature always stay), 3) the compact text.
        # 4) last resort for long titles/solutions: compact text with a shortened
        # title and no solution clause (was: whole project skipped at 623 > 600).
        short_title = (project.title or "").strip()
        if len(short_title) > 40:
            short_title = short_title[:39].rstrip() + "…"
        tight_text = self._strip_banned(
            self._tidy(
                self._env.get_template("compact_fa.j2").render(
                    **{
                        **context,
                        "project": project.model_copy(update={"title": short_title}),
                        "first_solution": "تحویل مرحله‌ای با بازبینی در هر مرحله",
                    }
                )
            ),
            rules,
        )
        for candidate in (full_text, *self._bullet_trimmed(full_text, limit), compact_text, tight_text):
            if not candidate or len(candidate) > limit:
                continue
            if validate_proposal(
                candidate,
                self.settings,
                amount,
                strict_length=False,
                hide_price=hide_price,
                profile=self.profile,
            ).ok:
                return Proposal(text=candidate, generated_by="template", latency_ms=0)

        compact_text = tight_text if len(tight_text) < len(compact_text) else compact_text
        report = validate_proposal(
            compact_text,
            self.settings,
            amount,
            strict_length=False,
            hide_price=hide_price,
            profile=self.profile,
        )
        if not report.ok:
            raise ProposalError("قالب پیشنهاد معتبر نیست: " + "؛ ".join(report.issues))
        raise ProposalError(
            f"متن پیشنهادی از سقف {limit} کاراکتر بلندتر است؛ "
            "در /style مقدار «حداکثر طول» را بزرگ‌تر کن (حداقل ۷۰۰)."
        )

    # ------------------------------------------------------------- helpers
    @staticmethod
    def _tidy(text: str) -> str:
        text = re.sub(r"\n{3,}", "\n\n", text)
        text = re.sub(r"[ \t]+\n", "\n", text)
        return text.strip()

    @staticmethod
    def _bullet_trimmed(text: str, limit: int) -> list[str]:
        """Progressively shorter versions of ``text`` (one bullet fewer at a time).

        The closing paragraph (price + delivery) and the signature are the parts
        validation needs, so they are never cut — only bullet lines are removed.
        """
        lines = text.split("\n")
        versions: list[str] = []
        while True:
            bullets = [i for i, line in enumerate(lines) if line.strip().startswith("•")]
            if len(bullets) <= 1:
                return versions
            del lines[bullets[-1]]
            candidate = "\n".join(lines)
            if len(candidate) <= limit:
                versions.append(candidate)


__all__ = ["ProposalGenerator", "ProposalError", "sanitize_llm_text", "validate_proposal", "format_toman"]
