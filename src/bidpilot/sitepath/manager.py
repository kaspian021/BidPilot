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
    return result.status in (SubmissionStatus.SUBMITTED, SubmissionStatus.DRY_RUN)


def legacy_failure_is_structural(result: SubmissionResult) -> bool:
    """Did the built-in flow fail because it no longer understands the page?"""
    if is_success(result) or result.subscription_required:
        return False
    debug = result.payload_debug or {}
    if debug.get("limit") or debug.get("transient"):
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
    ) -> SubmissionResult:
        active = self.store.active(site)
        if active is None:
            result = await legacy()
            if not legacy_failure_is_structural(result):
                return result
            learned = await self._learn_and_store(site, llm_factory, learn_kwargs, origin="learned", hint="")
            if learned is None:
                return result  # keep the original, more specific diagnosis
            return await self._play(site, learned, run_kwargs, llm_factory, learn_kwargs)
        version, playbook = active
        return await self._play(site, (version, playbook), run_kwargs, llm_factory, learn_kwargs)

    async def _play(
        self, site, active, run_kwargs, llm_factory, learn_kwargs, *, healed: bool = False
    ) -> SubmissionResult:
        version, playbook = active
        result = await self._run()(playbook, version=version, **run_kwargs)
        debug = result.payload_debug if isinstance(result.payload_debug, dict) else {}
        if is_success(result):
            self.store.record(site, version, True)
            obs.event("playbook_run", site=site, version=version, ok=True)
            return result
        if not debug.get("path_problem"):
            return result  # limit / captcha / login / network / site message: the path is fine
        streak = self.store.record(site, version, False)
        obs.event("playbook_run", site=site, version=version, ok=False, streak=streak)
        if healed:
            # A just-learned version that fails at once: go back to the last good one.
            if streak >= ROLLBACK_AFTER or self.store.stats(site, version).get("ok", 0) == 0:
                previous = self.store.rollback(site)
                if previous is not None:
                    obs.event("playbook_rollback", site=site, from_version=version, to_version=previous)
            return result
        ok_before = int(self.store.stats(site, version).get("ok", 0))
        threshold = RELEARN_AFTER if ok_before else RELEARN_AFTER_UNVERIFIED
        if streak >= threshold and self.store.can_relearn(site, DAILY_RELEARN_CAP):
            hint = f"The stored path (version {version}) stopped working: {result.message[:160]}"
            fresh = await self._learn_and_store(
                site, llm_factory, learn_kwargs, origin="relearned", hint=hint
            )
            if fresh is not None:
                result = await self._play(site, fresh, run_kwargs, llm_factory, learn_kwargs, healed=True)
                result.payload_debug = {**(result.payload_debug or {}), "playbook_relearned": True}
        return result

    async def _learn_and_store(self, site, llm_factory, learn_kwargs, *, origin: str, hint: str):
        async with self._lock(site):
            # another user may have learned it while we waited for the lock
            current = self.store.active(site)
            if origin == "learned" and current is not None:
                return current
            if time.monotonic() < self._cooldown.get(site, 0.0):
                return None
            llm = llm_factory()
            if llm is None:
                return None
            if origin == "relearned":
                self.store.mark_relearn(site)
            started = time.monotonic()
            try:
                outcome = await self._learn()(
                    site=site, llm_client=llm, origin=origin, hint=hint, **learn_kwargs
                )
            except Exception as exc:  # noqa: BLE001 - learning must never break a bid
                log.warning("[PLAYBOOK] learn crashed site=%s error_type=%s", site, type(exc).__name__)
                self._cooldown[site] = time.monotonic() + _LEARN_COOLDOWN_TRANSIENT
                return None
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
                # site limit / quota is not a failure to learn; try again soon after reset
                wait = _LEARN_COOLDOWN_TRANSIENT if (outcome.transient or outcome.limit) else _LEARN_COOLDOWN
                self._cooldown[site] = time.monotonic() + wait
                return None
            version = self.store.save_new(site, outcome.playbook)
            log.info("[PLAYBOOK] stored site=%s version=%s origin=%s", site, version, origin)
            return version, outcome.playbook
