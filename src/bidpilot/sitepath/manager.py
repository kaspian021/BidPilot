"""Orchestrates "use the shared path -> learn it once -> heal it when the site changes".

Decision table for one bid on a site:

* a stored path exists  -> replay it. Only *path problems* (element missing, no sign of
  success without any site message) count against it; limits, captcha, login, network and
  site messages never do.
* no stored path        -> try the site's built-in flow first (free). Only if that fails
  *structurally* is the user's own LLM asked to learn the path (once, shared by everyone).
* stored path keeps failing (3 in a row; 2 if it never worked) -> AI re-learns it, at most
  twice a day per site; if the new version is worse the previous one is restored.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .. import obs
from ..models import SubmissionResult, SubmissionStatus
from .store import PlaybookStore

log = logging.getLogger(__name__)

RELEARN_AFTER = 3
RELEARN_AFTER_UNVERIFIED = 2
ROLLBACK_AFTER = 2
DAILY_RELEARN_CAP = 2
_LEARN_COOLDOWN = 1800.0
_LEARN_COOLDOWN_TRANSIENT = 300.0

_STRUCTURAL_TEXT = re.compile(
    r"فرم\s*HTML\s*ارسال\s*پیشنهاد\s*شناسایی\s*نشد|فیلد\s*متن\s*پیشنهاد\s*در\s*فرم\s*شناسایی\s*نشد|"
    r"فرم\s*پیشنهاد.*باز\s*نشد|دکمه.{0,30}(پیدا|یافت)\s*نشد|JavaScript|data-href",
)

Runner = Callable[..., Awaitable[SubmissionResult]]
Learner = Callable[..., Awaitable[Any]]


def is_success(result: SubmissionResult) -> bool:
    """Only a confirmed marketplace acceptance validates a shared route."""
    return result.status is SubmissionStatus.SUBMITTED


def _learning_skip_reason(result: SubmissionResult) -> str:
    """Why a failed bid must not start a learning round ("" = it may)."""
    debug = result.payload_debug if isinstance(result.payload_debug, dict) else {}
    code = str(debug.get("reason_code") or "")
    if code == "not_logged_in":
        return "not_logged_in (the page is the guest view, not a broken path)"
    if code == "form_not_opened":
        return "form_not_opened (the form is client-rendered; a static snapshot has no fields)"
    return ""


def legacy_failure_is_structural(result: SubmissionResult) -> bool:
    """Did the built-in flow fail because it no longer understands the page?"""
    if is_success(result) or result.subscription_required:
        return False
    debug = result.payload_debug or {}
    if debug.get("limit") or debug.get("transient"):
        return False
    # A guest page has no form by design. That is a session problem, not a
    # broken path: never spend a learning round on it.
    if debug.get("reason_code") == "not_logged_in":
        return False
    # A client-rendered form never appears in a static page snapshot, so the
    # learner would invent selectors against the same HTML for six rounds.
    if debug.get("reason_code") == "form_not_opened":
        return False
    if debug.get("path_problem"):
        return True
    return bool(_STRUCTURAL_TEXT.search(result.message or ""))


class SitePathManager:
    def __init__(
        self,
        store: PlaybookStore | None = None,
        *,
        runner: Runner | None = None,
        learner: Learner | None = None,
    ):
        self.store = store or PlaybookStore()
        self._runner = runner
        self._learner = learner
        self._locks: dict[str, asyncio.Lock] = {}
        self._cooldown: dict[str, float] = {}
        #: why the last learning attempt for a site produced no path (shown in diagnostics)
        self.last_learn_reason: dict[str, str] = {}

    # lazily imported so tests without playwright can still inject fakes
    def _run(self) -> Runner:
        if self._runner is None:
            from .executor import run_playbook

            self._runner = run_playbook
        return self._runner

    def _learn(self) -> Learner:
        if self._learner is None:
            from .learner import learn_site_path

            self._learner = learn_site_path
        return self._learner

    def _lock(self, site: str) -> asyncio.Lock:
        return self._locks.setdefault(site, asyncio.Lock())

    # ------------------------------------------------------------------ main
    async def submit(
        self,
        *,
        site: str,
        legacy: Callable[[], Awaitable[SubmissionResult]],
        llm_factory: Callable[[], Any | None],
        run_kwargs: dict[str, Any],
        learn_kwargs: dict[str, Any],
        owner_id: str | None = None,
    ) -> SubmissionResult:
        owner = str(owner_id or "default")
        active = self.store.active(site)
        pending = self.store.pending_candidate(site, owner_id=owner)

        # A candidate may be replayed for later projects, but it remains
        # private to this site's shared store until the marketplace confirms
        # a real submission. A structural pre-submit failure is safe to drop.
        if pending is None and self.store.has_pending_candidate(site) and active is None:
            return SubmissionResult(
                status=SubmissionStatus.FAILED,
                message="مسیر ارسال پیشنهاد این سایت هنوز در حال اعتبارسنجی است؛ پس از تأیید اولین ارسال برای همه فعال می‌شود. فعلاً این پروژه ارسال نشد.",
                payload_debug={"shared_candidate_pending": True},
            )

        if pending is not None:
            # The unverified route can only be replayed by the user who learned it.
            async with self._lock(site):
                pending = self.store.pending_candidate(site, owner_id=owner)
                active = self.store.active(site)
                if pending is not None:
                    return await self._try_candidate(
                        site,
                        pending,
                        run_kwargs,
                        expected_active=active[0] if active else None,
                        owner_id=owner,
                    )
            if active is not None:
                return await self._play_active(
                    site, active, run_kwargs, llm_factory, learn_kwargs, owner_id=owner
                )
            if self.store.has_pending_candidate(site):
                return SubmissionResult(
                    status=SubmissionStatus.FAILED,
                    message="مسیر ارسال پیشنهاد این سایت هنوز در حال اعتبارسنجی است؛ پس از تأیید اولین ارسال برای همه فعال می‌شود. فعلاً این پروژه ارسال نشد.",
                    payload_debug={"shared_candidate_pending": True},
                )

        if active is not None:
            return await self._play_active(
                site, active, run_kwargs, llm_factory, learn_kwargs, owner_id=owner
            )

        # Serialize first-time discovery per site. Another user's successful
        # first bid may have activated a route while this request was waiting.
        async with self._lock(site):
            active = self.store.active(site)
            if active is None:
                pending = self.store.pending_candidate(site, owner_id=owner)
                if pending is not None:
                    return await self._try_candidate(
                        site, pending, run_kwargs, expected_active=None, owner_id=owner
                    )
                if self.store.has_pending_candidate(site):
                    return SubmissionResult(
                        status=SubmissionStatus.FAILED,
                        message="مسیر ارسال پیشنهاد این سایت هنوز در حال اعتبارسنجی است؛ پس از تأیید اولین ارسال برای همه فعال می‌شود. فعلاً این پروژه ارسال نشد.",
                        payload_debug={"shared_candidate_pending": True},
                    )

                result = await legacy()
                if not legacy_failure_is_structural(result):
                    reason = _learning_skip_reason(result)
                    if reason:
                        self.last_learn_reason[site] = reason
                        log.info("[PLAYBOOK] learning skipped site=%s reason=%s", site, reason)
                    return result
                candidate = await self._learn_and_store_locked(
                    site, llm_factory, learn_kwargs, origin="learned", hint="", owner_id=owner
                )
                if candidate is None:
                    reason = self.last_learn_reason.get(site)
                    if reason:
                        result.payload_debug = {**(result.payload_debug or {}), "learn_failed": reason}
                    return result
                return await self._try_candidate(
                    site, candidate, run_kwargs, expected_active=None, owner_id=owner
                )

        # Do not run an active route while holding the bootstrap lock: after
        # repeated structural failures it may need that same lock to heal.
        active = self.store.active(site)
        if active is not None:
            return await self._play_active(
                site, active, run_kwargs, llm_factory, learn_kwargs, owner_id=owner
            )
        return await legacy()

    @staticmethod
    def _safe_to_fallback(result: SubmissionResult) -> bool:
        """Fallback only when the candidate failed before the one-shot submit click."""
        debug = result.payload_debug if isinstance(result.payload_debug, dict) else {}
        return bool(debug.get("path_problem") and not debug.get("submitted_click"))

    async def _try_candidate(
        self,
        site: str,
        candidate: tuple[int, Any],
        run_kwargs: dict[str, Any],
        *,
        expected_active: int | None,
        owner_id: str,
    ) -> SubmissionResult:
        version, playbook = candidate
        result = await self._run()(playbook, version=version, **run_kwargs)
        debug = result.payload_debug if isinstance(result.payload_debug, dict) else {}
        if result.status is SubmissionStatus.SUBMITTED:
            if self.store.activate_candidate(
                site, version, expected_active=expected_active, owner_id=owner_id
            ):
                self.store.record(site, version, True)
                obs.event("playbook_activated", site=site, version=version, confirmed=True)
                log.info("[PLAYBOOK] activated site=%s version=%s after confirmed submission", site, version)
            else:
                # Another request may have changed the active version. Never
                # overwrite newer shared knowledge without the pending lease.
                log.warning("[PLAYBOOK] candidate activation lost race site=%s version=%s", site, version)
        elif debug.get("path_problem") and not debug.get("submitted_click"):
            self.store.discard_candidate(site, version, owner_id=owner_id)
            obs.event("playbook_candidate_discarded", site=site, version=version, reason="structural")
        else:
            # Network/auth/limit/site notices and unconfirmed post-click outcomes
            # are inconclusive; preserve the candidate but never promote it.
            obs.event("playbook_candidate_pending", site=site, version=version, status=result.status.value)
        return result

    async def _play_active(
        self,
        site: str,
        active: tuple[int, Any],
        run_kwargs: dict[str, Any],
        llm_factory: Callable[[], Any | None],
        learn_kwargs: dict[str, Any],
        *,
        owner_id: str,
    ) -> SubmissionResult:
        version, playbook = active
        result = await self._run()(playbook, version=version, **run_kwargs)
        debug = result.payload_debug if isinstance(result.payload_debug, dict) else {}
        if result.status is SubmissionStatus.SUBMITTED:
            self.store.record(site, version, True)
            obs.event("playbook_run", site=site, version=version, ok=True)
            return result
        if result.status is SubmissionStatus.DRY_RUN:
            # A dry run proves selectors and field filling, not that the site
            # accepted a bid. It must not validate a shared production route.
            return result
        if not debug.get("path_problem") or debug.get("submitted_click"):
            return result

        streak = self.store.record(site, version, False)
        obs.event("playbook_run", site=site, version=version, ok=False, streak=streak)
        ok_before = int(self.store.stats(site, version).get("ok", 0))
        threshold = RELEARN_AFTER if ok_before else RELEARN_AFTER_UNVERIFIED
        if streak < threshold or not self.store.can_relearn(site, DAILY_RELEARN_CAP):
            return result
        hint = f"The stored path (version {version}) stopped working: {result.message[:160]}"
        candidate = await self._learn_and_store(
            site, llm_factory, learn_kwargs, origin="relearned", hint=hint, owner_id=owner_id
        )
        if candidate is None:
            return result
        healed = await self._try_candidate(
            site, candidate, run_kwargs, expected_active=version, owner_id=owner_id
        )
        if healed.status is SubmissionStatus.SUBMITTED:
            healed.payload_debug = {**(healed.payload_debug or {}), "playbook_relearned": True}
        elif self._safe_to_fallback(healed):
            # The new route failed before any submit click; leave the known
            # active version untouched and return its diagnosis this cycle.
            pass
        return healed

    async def _learn_and_store(
        self, site, llm_factory, learn_kwargs, *, origin: str, hint: str, owner_id: str
    ):
        async with self._lock(site):
            return await self._learn_and_store_locked(
                site, llm_factory, learn_kwargs, origin=origin, hint=hint, owner_id=owner_id
            )

    async def _learn_and_store_locked(
        self, site, llm_factory, learn_kwargs, *, origin: str, hint: str, owner_id: str
    ):
        # Reuse an outstanding candidate instead of spending another LLM call.
        pending = self.store.pending_candidate(site, owner_id=owner_id)
        if pending is not None:
            return pending
        if self.store.has_pending_candidate(site):
            return None
        current = self.store.active(site)
        if origin == "learned" and current is not None:
            return None
        remaining = self._cooldown.get(site, 0.0) - time.monotonic()
        if remaining > 0:
            self.last_learn_reason[site] = (
                f"cooldown ({int(remaining)}s left after: {self.last_learn_reason.get(site, 'a failed attempt')})"
            )
            log.info("[PLAYBOOK] learning skipped site=%s reason=%s", site, self.last_learn_reason[site])
            return None
        llm = llm_factory()
        if llm is None:
            self.last_learn_reason[site] = "no_llm_configured"
            log.warning(
                "[PLAYBOOK] learning skipped site=%s reason=no LLM key/model available for the user", site
            )
            return None
        if origin == "relearned":
            self.store.mark_relearn(site)
        started = time.monotonic()
        # The built-in learner remembers selectors that failed here before, so a
        # later run does not repeat the same mistake (e.g. clicking a
        # "create-project" control that leaves the project page).
        kwargs = dict(learn_kwargs)
        if self._learner is None and "known_bad_selectors" not in kwargs:
            kwargs["known_bad_selectors"] = self.store.bad_selectors(site)
        try:
            outcome = await self._learn()(site=site, llm_client=llm, origin=origin, hint=hint, **kwargs)
        except Exception as exc:  # noqa: BLE001 - learning must never break a bid
            log.warning(
                "[PLAYBOOK] learn crashed site=%s error_type=%s", site, type(exc).__name__, exc_info=True
            )
            self.last_learn_reason[site] = f"crashed:{type(exc).__name__}"
            self._cooldown[site] = time.monotonic() + _LEARN_COOLDOWN_TRANSIENT
            return None
        for bad in getattr(outcome, "bad_selectors", None) or []:
            self.store.add_bad_selector(site, bad, f"failed in {origin} learning round")
        obs.event(
            "playbook_learn",
            site=site,
            origin=origin,
            ok=outcome.playbook is not None,
            reason=outcome.reason,
            rounds=outcome.rounds,
            ms=int((time.monotonic() - started) * 1000),
        )
        if outcome.playbook is None:
            self.last_learn_reason[site] = f"{outcome.reason or 'unknown'} after {outcome.rounds} round(s)"
            log.warning(
                "[PLAYBOOK] learning FAILED site=%s reason=%s rounds=%s transient=%s blocked=%s steps=%s",
                site,
                outcome.reason,
                outcome.rounds,
                outcome.transient,
                outcome.blocked,
                " || ".join(outcome.log)[-900:],
            )
            wait = _LEARN_COOLDOWN_TRANSIENT if (outcome.transient or outcome.limit) else _LEARN_COOLDOWN
            self._cooldown[site] = time.monotonic() + wait
            return None
        version = self.store.save_candidate(site, outcome.playbook, owner_id=owner_id)
        if version is None:
            return None
        log.info(
            "[PLAYBOOK] candidate stored site=%s version=%s origin=%s awaiting_real_submission",
            site,
            version,
            origin,
        )
        return self.store.get_version(site, version)
