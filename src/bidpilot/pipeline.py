"""The bid pipeline: fetch → filter → dedupe → price → write → submit → notify.

Every step is independently observable (DB rows + log + notification), so a failure in
one project never stops the batch and every decision can be explained later.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import obs
from .config import AppConfig
from .error_analyzer import ACCOUNT_STOP_CATEGORIES, AUTH_CATEGORIES, analyze_error, analyze_with_llm
from .filters import ProjectFilter
from .models import (
    BidPlan,
    Event,
    EventKind,
    Project,
    SkipReason,
    SubmissionResult,
    SubmissionStatus,
)
from .notifications.base import NotifierDispatcher
from .pricing.strategy import PricingConfig, PricingStrategy
from .proposals.generator import ProposalError, ProposalGenerator
from .ratelimit import RateLimiter
from .repositories import Repository
from .sources.base import (
    AuthenticationRequiredError,
    JavaScriptRequiredError,
    Source,
    SourceError,
    SubscriptionRequiredError,
    TransientSourceError,
)
from .text import parse_days

log = logging.getLogger(__name__)

_SYSTEMIC_STREAK = 3
_SYSTEMIC_CATEGORIES = {
    "form_not_opened",
    "submit_button_missing",
    "form_rejected",
    "browser_closed",
    "timeout",
    "csrf_error",
}

#: (user, source, project) -> (consecutive failed submissions, monotonic time until which we skip).
#: Without this a project whose form is rejected every time is re-generated (LLM) and
#: re-submitted (browser) on every poll, burning minutes and quota for nothing.
_SUBMIT_FAILURES: dict[tuple[str, str, str], tuple[int, float]] = {}
_MAX_SUBMIT_FAILURES = 2
#: signature of an unknown error -> AI explanation (one cheap LLM call per distinct error, not per project)
_AI_ANALYSIS_CACHE: dict[str, dict[str, str]] = {}
_FAILURE_COOLDOWN_SECONDS = 45 * 60


@dataclass
class RunReport:
    source: str = ""
    fetched: int = 0
    new: int = 0
    duplicates: int = 0
    submitted: int = 0
    dry_run: int = 0
    skipped: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)
    #: True when the account session is invalid; the scheduler must stop searching.
    authentication_failed: bool = False
    #: True when the site (transiently) demands browser JavaScript; the
    #: scheduler pauses this source with a cooldown instead of stopping.
    javascript_required: bool = False
    #: True when the site says the subscription/daily quota is exhausted — hard stop.
    subscription_required: bool = False
    #: the site's wording for the subscription problem (shown to the user)
    subscription_message: str = ""
    #: the subscription stop is the *daily* bid quota (clears at the daily reset), not an expiry
    daily_limit: bool = False
    #: the same non-project-specific failure kept repeating (category); the batch was cut short
    systemic_failure: str = ""
    systemic_detail: str = ""
    #: consecutive same-category failures so far (the next identical one is not announced again)
    failure_streak: int = 0
    #: human-readable reason -> how many projects were skipped for it
    skip_reasons: dict[str, int] = field(default_factory=dict)
    #: titles of the projects that made it all the way to a proposal
    proposed: list[str] = field(default_factory=list)
    #: the real reason the LLM failed (shown to the user instead of "template")
    llm_error: str = ""
    #: the plan cap that stopped this run ("hour" | "day" | "month" | "gap"), with the wording to show
    limit_code: str = ""
    limit_reason: str = ""
    limit_retry_after: int = 0
    #: pages the AI read while discovering projects (0 = selector mode)
    ai_pages: int = 0
    ai_calls: int = 0
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def has_news(self) -> bool:
        # Auth / subscription / JS failures are surfaced by the runner as a
        # dedicated, actionable message rather than a duplicate generic digest.
        if (
            self.authentication_failed
            or self.javascript_required
            or self.subscription_required
            or self.systemic_failure
        ):
            return False
        return bool(
            self.new
            or self.submitted
            or self.failed
            or self.errors
            or self.limit_code in ("hour", "day", "month")
        )

    def digest_lines(self, *, limit: int = 4) -> list[str]:
        """Compact, group-by-reason report — one message per cycle instead of 50."""
        head = (
            f"گزارش {self.source}\n"
            f"🔎 {self.fetched} پروژه بررسی شد · 🆕 {self.new} جدید · "
            f"✅ {self.submitted} ارسال · 🧪 {self.dry_run} آزمایشی · ⏭ {self.skipped} رد"
        )
        lines = [head]
        if self.proposed:
            shown = "، ".join(self.proposed[:limit])
            extra = len(self.proposed) - limit
            lines.append(f"📝 پیشنهاد برای: {shown}" + (f" و {extra} مورد دیگر" if extra > 0 else ""))
        for reason, count in sorted(self.skip_reasons.items(), key=lambda kv: -kv[1])[:limit]:
            if reason.startswith("متن پیشنهاد تولید نشد:"):
                continue
            lines.append(f"⏭ {count}× {reason}")
        if any("بودجه" in reason and "اعلام نشده" in reason for reason in self.skip_reasons):
            lines.append(
                "💡 این سایت بودجه را در صفحه نشان نمی‌دهد؛ "
                "در /filters «بودجه الزامی» را خاموش کن تا بررسی شود."
            )
        if self.ai_pages:
            lines.append(
                f"🧭 جست‌وجوی هوشمند: {self.ai_pages} صفحه خوانده شد ({self.ai_calls} درخواست به مدل)"
            )
        if self.llm_error:
            lines.append("🤖 اتصال هوش مصنوعی تأیید نشد؛ تنظیمات /llm را بررسی کن.")
        return lines

    def summary(self) -> str:
        return (
            f"{self.source}: دریافت {self.fetched} | جدید {self.new} | تکراری {self.duplicates}"
            f" | ارسال {self.submitted} | آزمایشی {self.dry_run} | رد {self.skipped} | خطا {self.failed}"
        )


class BidPipeline:
    def __init__(
        self,
        config: AppConfig,
        repo: Repository,
        generator: ProposalGenerator,
        notifiers: NotifierDispatcher,
        rate_limiter: RateLimiter,
        sources: dict[str, Source],
        pricing: PricingStrategy | None = None,
        *,
        live: bool | None = None,
        max_projects: int | None = None,
        user_chat_id: str | None = None,
    ) -> None:
        self.config = config
        self.repo = repo
        self.generator = generator
        self.notifiers = notifiers
        self.rate_limiter = rate_limiter
        self.sources = sources
        self.pricing = pricing or PricingConfig(**config.pricing).build()
        self.project_filter = ProjectFilter(
            config.filters,
            profile_skills=list(config.profile.skills_all),
            profile_role=config.profile.role,
        )
        from .filters import without_detail_constraints

        # Listing cards frequently omit project budgets; keep relevance and
        # safety filtering early, but defer all budget rules until detail fetch.
        self.pre_enrich_filter = ProjectFilter(
            without_detail_constraints(config.filters),
            profile_skills=list(config.profile.skills_all),
            profile_role=config.profile.role,
        )
        self.live = config.runtime.live if live is None else live
        self.max_projects = max_projects or config.runtime.max_projects_per_poll
        self.delivery_days = int(config.pricing.get("delivery_days", 14))
        self.user_chat_id = str(user_chat_id) if user_chat_id else None
        # Ensure limiter is scoped to the same user
        if self.user_chat_id and getattr(self.rate_limiter, "user_chat_id", None) != self.user_chat_id:
            try:
                self.rate_limiter = self.rate_limiter.for_user(self.user_chat_id)  # type: ignore[attr-defined]
            except Exception:
                pass

    # ------------------------------------------------------------------ runs
    async def run_once(self, source_names: list[str] | None = None) -> list[RunReport]:
        names = source_names or list(self.sources)
        reports: list[RunReport] = []
        for name in names:
            source = self.sources.get(name)
            if source is None:
                log.warning("Source %s not configured; skipping", name)
                continue
            reports.append(await self.run_source(source))
        return reports

    async def run_source(self, source: Source) -> RunReport:
        try:
            with obs.bind(source=source.name), obs.span("source_run", slow=300, source=source.name):
                return await self._run_source(source)
        except asyncio.CancelledError:
            log.warning(
                "[PIPELINE][CANCELLED] source=%s stage=source_run reason=%s",
                source.name,
                obs.stop_reason() or "unspecified",
            )
            raise

    async def _run_source(self, source: Source) -> RunReport:
        report = RunReport(source=source.name)
        try:
            # Never enter live project polling/submission with an unverified session.
            if self.live:
                try:
                    with obs.span("verify_session", slow=15):
                        session_ok, session_detail = await source.verify_session()
                except Exception as exc:
                    session_ok = False
                    session_detail = f"بررسی نشست با خطای {type(exc).__name__} متوقف شد."
                log.info(
                    "[PIPELINE][SESSION-CHECK] source=%s live=%s ok=%s detail=%r",
                    source.name,
                    self.live,
                    session_ok,
                    session_detail,
                )
                if not session_ok:
                    detail = session_detail or "وضعیت ورود تأیید نشد."
                    verify_report = getattr(source, "last_verify_report", {}) or {}
                    if verify_report.get("reason_code") == "anonymous_probe_unavailable":
                        raise TransientSourceError(
                            f"بررسی نشست «{source.name}» به‌دلیل خطای موقت ارتباط کامل نشد؛ "
                            f"در این نوبت هیچ پروژه‌ای جست‌وجو یا پیشنهادی ارسال نشد. {detail}"
                        )
                    raise AuthenticationRequiredError(
                        f"ارسال واقعی متوقف شد؛ احراز هویت «{source.name}» تأیید نشد: {detail}"
                    )

            # A full hourly/daily/monthly cap means nothing can be sent until it frees
            # up: do not even read the marketplace (saves requests, LLM calls and the
            # anti-bot risk of scraping for nothing). Polling resumes by itself.
            early = await self.rate_limiter.check(source.name)
            if early.hard:
                self._note_limit(report, early)
                log.info(
                    "[PIPELINE][LIMIT] source=%s code=%s retry_after=%ss (poll skipped)",
                    source.name,
                    early.code,
                    early.retry_after,
                )
                return report

            with obs.span("fetch_projects", slow=30) as fp:
                projects = await source.fetch_projects()
                fp["count"] = len(projects)
            report.fetched = len(projects)
            discovery = getattr(source, "last_discovery", None)
            if discovery is not None:
                report.ai_pages = int(getattr(discovery, "pages_read", 0) or 0)
                report.ai_calls = int(getattr(discovery, "llm_calls", 0) or 0)
            streak_category, streak = "", 0
            for project in projects[: self.max_projects]:
                try:
                    plan = await self.process_project(project, report)
                    streak_category, streak = self._systemic_streak(plan, streak_category, streak)
                    report.failure_streak = streak
                    if streak >= _SYSTEMIC_STREAK and not report.subscription_required:
                        analysis = analyze_error(plan.result.message if plan and plan.result else "")
                        report.systemic_failure = streak_category
                        report.systemic_detail = (
                            (plan.result.message or "")[:300] if plan and plan.result else ""
                        )
                        report.errors.append(
                            f"{streak} پیشنهاد پشت‌سرهم با یک علت شکست خورد ({analysis.get('title')}); "
                            "ادامهٔ این دور متوقف شد تا وقت و سهمیه هدر نرود."
                        )
                        obs.event(
                            "systemic_failure",
                            logging.ERROR,
                            category=streak_category,
                            streak=streak,
                            detail=report.systemic_detail,
                        )
                        break
                except Exception as exc:  # never let one project kill the batch
                    log.exception("Project %s failed", project.uid)
                    await self._rollback_quietly()
                    report.errors.append(f"{project.uid}: {str(exc).strip() or type(exc).__name__}")
                if report.limit_code in ("hour", "day", "month", "gap"):
                    # gap included: trying the rest of the list now would only
                    # skip every project against the same safety interval
                    log.info(
                        "[PIPELINE][LIMIT] source=%s code=%s stopping the current project batch",
                        source.name,
                        report.limit_code,
                    )
                    break
                if report.authentication_failed or report.javascript_required or report.subscription_required:
                    if report.subscription_required:
                        stop_reason = "STOP-SUBSCRIPTION"
                    elif report.authentication_failed:
                        stop_reason = "STOP-AUTH"
                    else:
                        stop_reason = "PAUSE-JAVASCRIPT"
                    log.error(
                        "[PIPELINE][%s] source=%s stopping the current project batch",
                        stop_reason,
                        source.name,
                    )
                    break
        except Exception as exc:  # fetch/auth failure for the whole source
            detail = str(exc).strip() or type(exc).__name__
            report.errors.append(detail)
            report.authentication_failed = isinstance(exc, AuthenticationRequiredError) or (
                not isinstance(exc, TransientSourceError)
                and any(
                    marker in detail.casefold()
                    for marker in ("احراز هویت", "نشست منقضی", "وارد حساب کاربری", "ورود به حساب")
                )
            )
            report.subscription_required = isinstance(exc, SubscriptionRequiredError) or any(
                marker in detail.casefold()
                for marker in (
                    "اشتراک",
                    "اعتبار کافی نیست",
                    "سقف ارسال",
                    "محدودیت روزانه",
                    "subscription",
                    "daily limit",
                )
            )
            # A JS interstitial on the *listing* page used to fall through as a
            # generic error and be retried (hammered) every poll interval.
            report.javascript_required = isinstance(exc, JavaScriptRequiredError)
            log.error(
                "Source cycle failed for %s: %s",
                source.name,
                detail,
                exc_info=log.isEnabledFor(logging.DEBUG),
            )
            if not (
                report.authentication_failed or report.javascript_required or report.subscription_required
            ):
                await self._notify_error(source.name, f"اجرای منبع «{source.name}» ناموفق بود: {detail}")
            elif report.subscription_required:
                report.subscription_message = detail
                log.error(
                    "[PIPELINE][SUBSCRIPTION-REQUIRED] source=%s no further bidding until subscription renewed",
                    source.name,
                )
            else:
                log.error(
                    "[PIPELINE][AUTH-REQUIRED] source=%s no project search or bidding will continue",
                    source.name,
                )
        finally:
            await self.repo.commit()  # persist whatever happened (incl. error events)
        log.info(report.summary())
        return report

    async def _filter_skip_plan(
        self, project: Project, report: RunReport, *, evaluator: ProjectFilter | None = None
    ) -> BidPlan | None:
        """Evaluate one filter stage; return a SKIPPED plan when the project is out."""
        active_filter = evaluator or self.project_filter
        # A dry-run never submits: defer the unknown-budget rule so sites that
        # never print a budget (Ponisha) can still complete the safety-proof
        # cycle with the pricing fallback. Live keeps the rule — a guessed
        # price must never be sent for real.
        defer_budget = not self.live
        # The site's own skills-filtered list is authoritative: keep the
        # project even when the local name check cannot confirm the skill.
        trust_site_skill_filter = bool((project.raw or {}).get("list_skill_filter") == "site")
        decision = active_filter.evaluate(
            project,
            listing_stage=evaluator is self.pre_enrich_filter,
            defer_budget=defer_budget,
            trust_site_skill_filter=trust_site_skill_filter,
        )
        log.debug(
            "[PIPELINE][FILTER] source=%s id=%s title=%r allowed=%s reason=%r "
            "require_budget=%s defer_budget=%s require_skill_match=%s site_skill_filter=%s "
            "skill_note=%s profile_skills=%r stage=%s",
            project.source,
            project.external_id,
            project.title,
            decision.allowed,
            decision.reason,
            active_filter.config.require_budget,
            defer_budget,
            active_filter.config.require_skill_match,
            trust_site_skill_filter,
            decision.skill_note,
            active_filter.skill_keywords,
            "pre_enrich" if evaluator is self.pre_enrich_filter else "final",
        )
        if decision.allowed:
            return None
        log.debug(
            "[PIPELINE][SKIPPED] source=%s id=%s title=%r reason=%r",
            project.source,
            project.external_id,
            project.title,
            decision.reason,
        )
        report.skipped += 1
        plan = BidPlan(
            project=project,
            result=SubmissionResult(status=SubmissionStatus.SKIPPED, message=decision.reason),
        )
        await self._emit_skip(project, decision.reason, report)
        return plan

    # -------------------------------------------------------------- one item
    async def process_project(self, project: Project, report: RunReport) -> BidPlan | None:
        try:
            with (
                obs.bind(project=project.external_id),
                obs.span("project", slow=120, title=str(project.title)[:60], url=project.url) as sp,
            ):
                plan = await self._process_project(project, report)
                sp["outcome"] = (
                    getattr(getattr(getattr(plan, "result", None), "status", None), "value", None) or "none"
                )
                return plan
        except asyncio.CancelledError:
            log.warning(
                "[PIPELINE][CANCELLED] source=%s id=%s stage=project reason=%s",
                project.source,
                project.external_id,
                obs.stop_reason() or "unspecified",
            )
            raise

    async def _process_project(self, project: Project, report: RunReport) -> BidPlan | None:
        # 1) Filter first; a rejected/observed project is never persisted.
        budget_debug = project.budget.model_dump() if project.budget else None
        raw = project.raw or {}
        log.debug(
            "[PIPELINE][CANDIDATE] source=%s id=%s title=%r url=%s "
            "budget=%r raw_budget_text=%r detail_budget_selector_text=%r "
            "detail_budget_text_used=%r detail_budget_source=%r skills=%r "
            "category=%r deadline=%r description_chars=%s",
            project.source,
            project.external_id,
            project.title,
            project.url,
            budget_debug,
            raw.get("budget_text", ""),
            raw.get("detail_budget_selector_text", ""),
            raw.get("detail_budget_text_used", ""),
            raw.get("detail_budget_source", ""),
            project.skills,
            project.category,
            project.employer_deadline,
            len(project.description or ""),
        )
        # 1) Reject irrelevant/unsafe listing cards cheaply, but do not reject
        # a missing budget yet: Ponisha and other SPA cards often omit it even
        # though the project detail page contains the employer's actual budget.
        skipped_plan = await self._filter_skip_plan(project, report, evaluator=self.pre_enrich_filter)
        if skipped_plan is not None:
            return skipped_plan

        # 2) Enrich only relevant candidates, then apply the full strict filter.
        # This avoids detail requests for unrelated projects without losing
        # projects whose budget is available only on their own detail page.
        enrich = getattr(self.sources.get(project.source), "enrich_project", None)
        if enrich is not None:
            try:
                enriched = await enrich(project)
            except Exception as exc:  # detail data is an upgrade, not a gate
                log.warning(
                    "[PIPELINE][ENRICH-FAILED] source=%s id=%s error_type=%s",
                    project.source,
                    project.external_id,
                    type(exc).__name__,
                )
                enriched = project
            if enriched is not None:
                project = enriched
                budget_debug = project.budget.model_dump() if project.budget else None
                raw = project.raw or {}

        # Budget/price constraints are authoritative only after the detail
        # page had a chance to provide a project-scoped value. Never guess one.
        skipped_plan = await self._filter_skip_plan(project, report)
        if skipped_plan is not None:
            return skipped_plan

        # The marketplace project page is the only authority for whether we
        # already bid. The database stores submission history for rate limits,
        # but must never determine whether a scanned project is a duplicate.
        bid_state: bool | None = False
        if self.live:
            try:
                bid_state = await self.sources[project.source].check_bid_status(project)
            except SourceError as exc:
                detail = str(exc).strip() or type(exc).__name__
                folded = detail.casefold()
                # Prefer the typed errors; substring matching on human-readable
                # Persian text stays only as a fallback for third-party sources.
                if isinstance(exc, AuthenticationRequiredError) or any(
                    marker in folded
                    for marker in ("احراز هویت", "نشست منقضی", "وارد حساب کاربری", "ورود به حساب")
                ):
                    if await self._session_really_dead(project.source):
                        report.authentication_failed = True
                        report.errors.append("ورود به حساب تأیید نشد؛ رصد و ارسال پیشنهاد متوقف می‌شود.")
                        log.error(
                            "[PIPELINE][AUTH-REQUIRED] source=%s id=%s stage=bid_status_check",
                            project.source,
                            project.external_id,
                        )
                    else:
                        # The account page proves we are logged in; the status
                        # check hit something else (JS gate/wrong endpoint).
                        # Skip this project once, never kill the scheduler.
                        reason = (
                            "بررسی وضعیت پیشنهاد ناموفق بود، اما ورود به حساب سالم است؛ "
                            "این پروژه این دور رد شد."
                        )
                        report.skipped += 1
                        await self._emit_skip(project, reason, report)
                        log.warning(
                            "[PIPELINE][AUTH-FALSE-ALARM] source=%s id=%s stage=bid_status_check",
                            project.source,
                            project.external_id,
                        )
                elif isinstance(exc, SubscriptionRequiredError):
                    report.subscription_required = True
                    report.subscription_message = str(exc)
                    report.errors.append(str(exc))
                    log.error(
                        "[PIPELINE][STOP-SUBSCRIPTION] source=%s id=%s stage=bid_status_check message=%r",
                        project.source,
                        project.external_id,
                        str(exc)[:180],
                    )
                elif isinstance(exc, JavaScriptRequiredError):
                    report.javascript_required = True
                    report.errors.append(
                        "صفحهٔ پروژه اجرای JavaScript در مرورگر را لازم دانست؛ "
                        "این منبع موقتاً متوقف می‌شود و خودکار دوباره تلاش می‌کند."
                    )
                    log.error(
                        "[PIPELINE][PAUSE-JAVASCRIPT] source=%s id=%s stage=bid_status_check",
                        project.source,
                        project.external_id,
                    )
                else:
                    reason = f"وضعیت پیشنهاد از صفحه قابل بررسی نبود؛ این بار ارسال نمی‌شود ({detail[:100]})."
                    report.skipped += 1
                    await self._emit_skip(project, reason, report)
                    log.warning(
                        "[PIPELINE][BID-STATUS-UNKNOWN] source=%s id=%s error=%r",
                        project.source,
                        project.external_id,
                        detail[:180],
                    )
                return None

        if bid_state is True:
            report.duplicates += 1
            log.info(
                "[PIPELINE][ALREADY-BIDDED] source=%s id=%s detected_by=project_page",
                project.source,
                project.external_id,
            )
            return None

        failure_key = (self.user_chat_id or "", project.source, str(project.external_id))
        failures, retry_after = _SUBMIT_FAILURES.get(failure_key, (0, 0.0))
        if failures >= _MAX_SUBMIT_FAILURES:
            remaining = retry_after - time.monotonic()
            if remaining > 0:
                reason = (
                    f"ارسال این پروژه {failures} بار پشت‌سرهم شکست خورد؛ "
                    f"حدود {int(remaining // 60) + 1} دقیقهٔ دیگر دوباره امتحان می‌شود."
                )
                report.skipped += 1
                await self._emit_skip(project, reason, report)
                log.info(
                    "[PIPELINE][FAILURE-COOLDOWN] source=%s id=%s failures=%s",
                    project.source,
                    project.external_id,
                    failures,
                )
                return None
            _SUBMIT_FAILURES.pop(failure_key, None)

        if bid_state is None and getattr(self.sources[project.source], "requires_bid_status_check", False):
            reason = "وضعیت پیشنهاد در صفحهٔ پروژه قابل تشخیص نبود؛ برای جلوگیری از ارسال تکراری رد شد."
            report.skipped += 1
            await self._emit_skip(project, reason, report)
            log.warning(
                "[PIPELINE][BID-STATUS-UNKNOWN] source=%s id=%s action=skip_to_avoid_duplicate",
                project.source,
                project.external_id,
            )
            return None

        # This count describes the current run; it is not persisted or deduped.
        report.new += 1

        if not self.config.runtime.notify_digest:
            await self.notifiers.dispatch(
                Event(kind=EventKind.NEW_PROJECT, title=project.title, project=project)
            )

        # 3) pricing
        pricing = self.pricing.price(project, project.budget)
        log.debug(
            "[PIPELINE][PRICING] source=%s id=%s title=%r budget=%r strategy=%s result=%r",
            project.source,
            project.external_id,
            project.title,
            budget_debug,
            getattr(self.pricing, "name", type(self.pricing).__name__),
            pricing.model_dump() if pricing is not None else None,
        )
        if pricing is None:
            log.warning(
                "[PIPELINE][NO-PRICE] source=%s id=%s title=%r budget=%r raw=%r",
                project.source,
                project.external_id,
                project.title,
                budget_debug,
                raw,
            )
            report.skipped += 1
            plan = BidPlan(
                project=project,
                result=SubmissionResult(
                    status=SubmissionStatus.SKIPPED,
                    message="قیمت‌گذاری امکان‌پذیر نبود.",
                ),
            )
            await self._emit_skip(project, "قیمت‌گذاری امکان‌پذیر نبود.", report)
            return plan

        amount = pricing.amount
        delivery = self.delivery_days
        # respect the timeline the employer asked for (never exceed it)
        hint = parse_days(project.employer_deadline)
        if hint and hint < delivery:
            delivery = hint

        # 4) rate limit / caps — reserve a slot before paying for the LLM. The slot is
        # shared with the user's other marketplaces running at the same time, so two
        # sites can never both take the last free bid of the hour.
        async with self.rate_limiter.slot(project.source) as rate:
            if not rate.allowed:
                report.skipped += 1
                plan = BidPlan(project=project, amount=amount, rationale=pricing.rationale)
                plan.result = SubmissionResult(status=SubmissionStatus.SKIPPED, message=rate.reason)
                self._note_limit(report, rate)
                await self._emit_skip(project, rate.reason, report)
                return plan
            return await self._propose_and_submit(project, report, pricing, amount, delivery)

    def _note_limit(self, report: RunReport, rate) -> None:
        """Remember the cap that stopped this run (first one wins) for the digest."""
        if not report.limit_code:
            report.limit_code = rate.code
            report.limit_reason = rate.reason
            report.limit_retry_after = int(rate.retry_after or 0)

    async def _propose_and_submit(
        self, project: Project, report: RunReport, pricing, amount: int, delivery: int
    ) -> BidPlan:
        """Steps 5-6: write the proposal, then send it (or dry-run). Runs inside a rate slot."""
        # 5) proposal — a text already paid for (user's LLM tokens) is reused when the *site* failed
        # transiently last time (page too slow, form did not open) instead of being regenerated.
        cache = self.__dict__.setdefault("_proposal_cache", {})
        cached = cache.get(project.uid)
        if cached and cached[1] == amount and cached[2] == delivery and time.monotonic() - cached[3] < 2700:
            proposal = cached[0]
            obs.event("proposal_reused", uid=project.uid, age_s=int(time.monotonic() - cached[3]))
        else:
            cached = None
        try:
            if cached is None:
                with obs.span("generate_proposal", slow=60):
                    proposal = await self.generator.generate(project, amount, delivery)
        except ProposalError as exc:
            report.skipped += 1
            plan = BidPlan(project=project, amount=amount, rationale=pricing.rationale)
            plan.result = SubmissionResult(status=SubmissionStatus.SKIPPED, message=str(exc))
            await self._emit_skip(project, f"متن پیشنهاد تولید نشد: {exc}", report)
            return plan

        if getattr(self.generator, "last_llm_error", "") and not report.llm_error:
            report.llm_error = str(self.generator.last_llm_error)
        report.proposed.append(project.title)
        plan = BidPlan(
            project=project,
            amount=amount,
            delivery_days=delivery,
            proposal=proposal,
            rationale=pricing.rationale,
        )

        # 6) submit (or dry run)
        started = time.monotonic()
        if not self.live:
            plan.result = SubmissionResult(
                status=SubmissionStatus.DRY_RUN, message="حالت آزمایشی: پیشنهاد ارسال نشد."
            )
            report.dry_run += 1
            await self.notifiers.dispatch(
                Event(
                    kind=EventKind.BID_DRY_RUN,
                    title=project.title,
                    project=project,
                    bid=plan,
                )
            )
            return plan

        try:
            with obs.span("submit_bid", slow=60):
                result = await self.sources[project.source].submit_bid(project, proposal, amount, delivery)
        except Exception as exc:
            log.exception("Submit crashed for %s", project.uid)
            result = SubmissionResult(status=SubmissionStatus.FAILED, message=f"خطای غیرمنتظره: {exc}")
        plan.result = result
        if result.status == SubmissionStatus.FAILED and (result.payload_debug or {}).get("transient"):
            cache[project.uid] = (proposal, amount, delivery, time.monotonic())
            if len(cache) > 50:
                cache.pop(next(iter(cache)))
        else:
            cache.pop(project.uid, None)
        obs.event(
            "bid_result",
            logging.INFO if result.status == SubmissionStatus.SUBMITTED else logging.WARNING,
            status=getattr(result.status, "value", str(result.status)),
            live=self.live,
            amount=amount,
            delivery_days=delivery,
            proposal_chars=len(str(getattr(proposal, "text", proposal) or "")),
            message=str(result.message or "")[:300],
        )
        outcome = self._classify_failure(result)
        if outcome is not None:
            category, analysis, code = outcome
            result.payload_debug["outcome"] = category
            if category in AUTH_CATEGORIES and code in (
                "not_logged_in",
                "login_required",
                "web_session_guest",
                "web_session_unproven",
            ):
                # The submit page itself showed the guest/login view: that is first-hand evidence
                # of a dead browser session, so do not spend more proposals on this batch.
                report.authentication_failed = True
                report.errors.append(analysis["title"])
                log.error(
                    "[PIPELINE][AUTH-REQUIRED] source=%s id=%s reason_code=%s stopping the batch",
                    project.source,
                    project.external_id,
                    code,
                )
            elif category in ACCOUNT_STOP_CATEGORIES:
                report.subscription_required = True
                report.daily_limit = category == "daily_limit"
                report.subscription_message = f"{analysis['title']} {analysis['action']}"
                report.errors.append(analysis["title"])
                log.error(
                    "[PIPELINE][STOP-ACCOUNT] source=%s id=%s category=%s",
                    project.source,
                    project.external_id,
                    category,
                )
        if self.live and any(
            marker in str(result.message or "").casefold()
            for marker in (
                "نشست منقضی شده",
                "نشست فعلی به‌عنوان واردشده تأیید نشد",
                "به مسیر ورود هدایت می‌شود",
                "ورود به حساب کاربری نیست",
            )
        ):
            if await self._session_really_dead(project.source):
                report.authentication_failed = True
                report.errors.append("ورود به حساب کاربری تأیید نشد؛ جست‌وجو و ارسال پیشنهاد متوقف می‌شود.")
                log.error(
                    "[PIPELINE][AUTH-REQUIRED] source=%s id=%s stopping after response indicated login/session failure",
                    project.source,
                    project.external_id,
                )
            else:
                # The POST bounced to /login but the session verifies fine:
                # an ordinary bid failure (JS gate / changed flow), not a
                # dead cookie. Count it as failed and keep the batch alive.
                log.warning(
                    "[PIPELINE][AUTH-FALSE-ALARM] source=%s id=%s submit bounced to login "
                    "but the session is verified; treating as an ordinary bid failure",
                    project.source,
                    project.external_id,
                )
        if getattr(result, "subscription_required", False):
            report.subscription_required = True
            report.daily_limit = (result.payload_debug or {}).get("limit") == "daily"
            report.subscription_message = result.message or "اشتراک به پایان رسیده است."
            report.errors.append(result.message or "اشتراک حساب به پایان رسیده؛ ادامهٔ ارسال ممکن نیست.")
            log.error(
                "[PIPELINE][STOP-SUBSCRIPTION] source=%s id=%s message=%r",
                project.source,
                project.external_id,
                result.message[:180] if result.message else "",
            )
        elif result.javascript_required:
            report.javascript_required = True
            report.errors.append(
                "سایت اجرای JavaScript در مرورگر را لازم دانست؛ "
                "این منبع موقتاً متوقف می‌شود و خودکار دوباره تلاش می‌کند."
            )
            log.error(
                "[PIPELINE][PAUSE-JAVASCRIPT] source=%s id=%s pausing after JavaScript requirement",
                project.source,
                project.external_id,
            )

        if result.status == SubmissionStatus.SUBMITTED:
            # Keep a minimal project identity only, so the bid row can reference
            # the marketplace item without storing the full scraped page data.
            # The proposal is already live on the marketplace at this point. A
            # local bookkeeping failure must never turn it into a "failed" bid or
            # poison the DB session for every following project.
            try:
                project_row = await self.repo.get_project_row_by_uid(project.source, project.external_id)
                if project_row is None:
                    project_row = await self.repo.save_project(project)
                await self.repo.save_bid(project_row.id, plan, user_chat_id=self.user_chat_id)
                # visible to the user's other marketplaces (other DB sessions) right now,
                # so their cap checks count this bid before it would be possible to overshoot
                await self.repo.commit()
            except Exception as exc:
                await self._rollback_quietly()
                detail = f"{type(exc).__name__}: {str(exc).splitlines()[0][:160] if str(exc) else ''}"
                log.error(
                    "[PIPELINE][SAVE-BID-FAILED] source=%s id=%s پیشنهاد در سایت ثبت شد ولی در دیتابیس محلی ذخیره نشد: %s",
                    project.source,
                    project.external_id,
                    detail,
                )
                report.errors.append(
                    f"{project.uid}: پیشنهاد ثبت شد ولی ذخیره‌ی محلی ناموفق بود ({detail}). "
                    "وضعیت از روی صفحهٔ سایت تشخیص داده می‌شود و ارسال تکراری انجام نمی‌شود."
                )
            report.submitted += 1
            _SUBMIT_FAILURES.pop((self.user_chat_id or "", project.source, str(project.external_id)), None)
        else:
            # Failed attempts stay in logs/reports only; persist accepted bids only.
            report.failed += 1
            await self._attach_ai_analysis(result)
            if self.live and not (report.subscription_required or report.authentication_failed):
                key = (self.user_chat_id or "", project.source, str(project.external_id))
                count = _SUBMIT_FAILURES.get(key, (0, 0.0))[0] + 1
                _SUBMIT_FAILURES[key] = (count, time.monotonic() + _FAILURE_COOLDOWN_SECONDS)
            log.warning(
                "Bid failed for %s: %s (%.0f ms)",
                project.uid,
                result.message,
                (time.monotonic() - started) * 1000,
            )

        is_timeout = (
            "تایم‌اوت" in (result.message or "")
            or "پاسخ مسیر ثبت پیشنهاد دریافت نشد" in (result.message or "")
            or "پس از کلیک، پاسخ" in (result.message or "")
            or "پاسخی نفرستاد" in (result.message or "")
        )
        repeated = (
            result.status == SubmissionStatus.FAILED
            and report.failure_streak >= 1
            and analyze_error(result.message or "", status_code=result.http_status)["category"]
            in _SYSTEMIC_CATEGORIES
        )
        if report.subscription_required or report.authentication_failed or repeated:
            # one dedicated message per site problem (app._dispatch_digest) instead of one per project
            obs.event(
                "notice_suppressed", reason="subscription" if report.subscription_required else "repeat"
            )
            return plan
        await self.notifiers.dispatch(
            Event(
                kind=EventKind.BID_SUBMITTED
                if result.status == SubmissionStatus.SUBMITTED
                else (EventKind.BID_SKIPPED if is_timeout else EventKind.ERROR),
                title=project.title,
                project=project,
                bid=plan,
            )
        )
        return plan

    # ------------------------------------------------------------- helpers
    async def _attach_ai_analysis(self, result: SubmissionResult) -> None:
        """Explain an *unrecognised* failure in plain Persian with the bot's own LLM.

        Known failures are explained instantly by the rule-based analyzer; the model is
        only consulted for new kinds of errors, once per distinct message, within 15 s,
        so a flaky provider can never slow the poll loop.
        """
        message = (result.message or "").strip()
        context = (result.payload_debug or {}).get("page_context")
        category = analyze_error(message, status_code=result.http_status)["category"] if message else ""
        # a "button missing" failure with a page snapshot is exactly the case where the rules
        # cannot say *why*; the page text usually can
        if not message or not (category == "unknown" or (category == "submit_button_missing" and context)):
            return
        signature = re.sub(r"\d+", "#", message)[:120] + "|" + str((context or {}).get("path", ""))
        analysis = _AI_ANALYSIS_CACHE.get(signature)
        if analysis is None:
            analysis = {}
            try:
                clients = self.generator._clients_ready()
                if clients:
                    found = await asyncio.wait_for(
                        analyze_with_llm(message, clients[0][1], context=context), timeout=20
                    )
                    analysis = found or {}
            except Exception as exc:  # noqa: BLE001 - analysis is a nicety, never a failure source
                log.debug("AI failure analysis skipped: %s", type(exc).__name__)
            _AI_ANALYSIS_CACHE[signature] = analysis
        if analysis:
            result.payload_debug["analysis"] = analysis

    @staticmethod
    def _classify_failure(result: SubmissionResult) -> tuple[str, dict[str, str], str] | None:
        """``(category, analysis, reason_code)`` for a FAILED result, ``None`` otherwise."""
        if result.status != SubmissionStatus.FAILED:
            return None
        debug = result.payload_debug if isinstance(result.payload_debug, dict) else {}
        code = str(debug.get("reason_code") or "")
        analysis = analyze_error(result.message or "", status_code=result.http_status, reason_code=code)
        return analysis["category"], analysis, code

    @staticmethod
    def _systemic_streak(plan: BidPlan | None, category: str, streak: int) -> tuple[str, int]:
        """Count consecutive failures that are about the site/browser, not about one project."""
        result = getattr(plan, "result", None)
        if result is None or result.status == SubmissionStatus.SUBMITTED:
            return "", 0
        if result.status != SubmissionStatus.FAILED:
            return category, streak
        found = analyze_error(result.message or "", status_code=result.http_status)["category"]
        if found not in _SYSTEMIC_CATEGORIES:
            return "", 0
        return (found, streak + 1) if found == category else (found, 1)

    async def _rollback_quietly(self) -> None:
        """Reset a DB session left in 'rolled back' state by a failed flush."""
        try:
            await self.repo.session.rollback()
        except Exception:  # pragma: no cover - rollback must never raise
            log.debug("session rollback failed", exc_info=True)

    async def _session_really_dead(self, source_name: str) -> bool:
        """Confirm a suspected auth failure with the account page itself.

        A submit/status redirect to /login is *not* proof the cookie died:
        in production the ParsCoders POST bounced to /login (JavaScript
        gate / wrong endpoint) while /dashboard verified the same session
        seconds earlier. Hard-stopping the scheduler on that guess sent the
        user through futile cookie-refresh loops. Only a failed
        ``verify_session`` may declare authentication dead; a verification
        *error* stays conservative (treats the session as dead).
        """
        source = self.sources.get(source_name)
        if source is None:
            return True
        try:
            ok, detail = await source.verify_session()
        except Exception as exc:
            log.warning(
                "[PIPELINE][AUTH-CONFIRM-FAILED] source=%s error_type=%s",
                source_name,
                type(exc).__name__,
            )
            return True
        log.info(
            "[PIPELINE][AUTH-CONFIRM] source=%s session_ok=%s detail=%r",
            source_name,
            ok,
            detail,
        )
        return not ok

    def _note_skip(self, report: RunReport, reason: str) -> None:
        key = (reason or "دلیل نامشخص").strip()
        report.skip_reasons[key] = report.skip_reasons.get(key, 0) + 1
        obs.event("project_skipped", reason=key[:200])

    async def _emit_skip(self, project: Project, reason: str, report: RunReport | None = None) -> None:
        if report is not None:
            self._note_skip(report, reason)
        # Skip decisions are summarized in logs/digests, never persisted per project.
        if self.config.runtime.notify_digest or not self.config.runtime.notify_on_skip:
            return
        event_kind = (
            EventKind.ERROR if reason.startswith("متن پیشنهاد تولید نشد:") else EventKind.BID_SKIPPED
        )
        await self.notifiers.dispatch(
            Event(
                kind=event_kind,
                title=project.title,
                project=project,
                body=f"دلیل: {reason}",
                bid=BidPlan(
                    project=project,
                    result=SubmissionResult(status=SubmissionStatus.SKIPPED, message=reason),
                ),
            )
        )

    async def _notify_error(self, source: str, message: str) -> None:
        """Log every failure, but only ping Telegram once per cooldown window."""
        title = f"خطا در منبع {source}"
        cooldown = self.config.runtime.notify_error_cooldown_seconds
        last = await self.repo.last_event_at(EventKind.ERROR.value, title)
        await self.repo.log_event(Event(kind=EventKind.ERROR, title=title, body=message))
        now = datetime.now(timezone.utc)
        if last is not None:  # `last` may be naive (SQLite) -> normalize
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            if (now - last).total_seconds() < cooldown:
                log.debug("Error notification throttled for %s", source)
                return
        await self.notifiers.dispatch(Event(kind=EventKind.ERROR, title=title, body=message))

    @property
    def skip_reasons(self) -> list[str]:
        return [reason.value for reason in SkipReason]
