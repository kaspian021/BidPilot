"""Shared login paths: reuse what a previous user proved, learn only when nothing is stored."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from .. import obs
from .login_runner import LoginOutcome, LoginSession
from .login_schema import LoginPath, parse_login_path
from .store import PlaybookStore

log = logging.getLogger(__name__)

RELEARN_AFTER = 2
DAILY_RELEARN_CAP = 2


#: Bump when the captcha/external/unsafe detection changes: older "manual only" verdicts
#: may have been false positives and are re-checked instead of being trusted forever.
DETECTOR_VERSION = 3
MANUAL_ONLY_TTL = timedelta(hours=6)


class LoginPathManager:
    def __init__(self, store: PlaybookStore | None = None) -> None:
        self.store = store or PlaybookStore(Path("data/sitepaths"), suffix=".login", parser=parse_login_path)

    def state(self, site: str) -> dict[str, Any]:
        """Operational state shared by every user of this marketplace."""
        metadata = self.store.metadata(site)
        active = self.store.active(site)
        status = str(metadata.get("login_state") or ("ready" if active else "unlearned"))
        if active is None and status == "ready":
            status = "unlearned"
        if status == "manual_only" and self._manual_only_stale(metadata):
            status = "unlearned" if active is None else "paused"
        if status == "relearning":
            started_raw = str(metadata.get("relogin_started_at") or "")
            try:
                started = datetime.fromisoformat(started_raw)
                if started.tzinfo is None:
                    started = started.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) - started > timedelta(minutes=10):
                    # Recover abandoned learning sessions; the next user may claim the analysis.
                    status = "paused"
            except ValueError:
                status = "paused"
        if active is not None and status == "ready":
            stats = self.store.stats(site, active[0])
            if int(stats.get("streak", 0)) >= RELEARN_AFTER:
                # Repeated structural mismatches pause the shared route even when
                # the daily re-analysis quota has been reached.
                status = "paused"
        return {
            **metadata,
            "login_state": status,
            "relogin_owner": "" if status == "paused" else str(metadata.get("relogin_owner") or ""),
            "has_path": active is not None,
        }

    @staticmethod
    def _manual_only_stale(metadata: dict[str, Any]) -> bool:
        """A captcha/external verdict from an older detector or older than the TTL is re-checked."""
        if int(metadata.get("login_state_detector") or 0) != DETECTOR_VERSION:
            return True
        try:
            at = datetime.fromisoformat(str(metadata.get("login_state_at") or ""))
        except ValueError:
            return True
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - at > MANUAL_ONLY_TTL

    def is_available(self, site: str) -> bool:
        state = self.state(site)
        if state["login_state"] == "manual_only":
            # The site requires CAPTCHA or an external identity provider. A user's
            # own manually issued session may be used, but no shared auto-login path.
            return True
        return bool(state["has_path"] and state["login_state"] == "ready" and self.stored(site) is not None)

    def pending(self, site: str) -> tuple[int, LoginPath] | None:
        """A sanitized but unproven route; usable only to attempt login, never for bidding."""
        metadata = self.store.metadata(site)
        return self.store.get_version(site, metadata.get("pending_version"))

    def registered_profile(self, site: str) -> LoginPath | None:
        """Return the inactive login analysis created during custom-site registration."""
        try:
            from ..site_registry import SiteAnalysis, get_site_registry

            record = get_site_registry().get(site)
            if not record or record.get("status") != "approved":
                return None
            analysis = SiteAnalysis.model_validate(record.get("analysis") or {})
            profile = analysis.login_profile
            if profile is None or profile.site != site:
                return None
            return profile
        except Exception as exc:  # noqa: BLE001 - absence of a seed falls back to live analysis
            log.info("[LOGIN_PATH] registered seed unavailable site=%s error=%s", site, type(exc).__name__)
            return None

    def save_pending(self, site: str, path: LoginPath, *, owner_id: str) -> int:
        """Save the first AI analysis provisionally; keep it inactive until a real login succeeds."""
        version = self.store.save_provisional(site, path, owner_id=owner_id)
        if version is None:
            obs.event(
                "login_path_pending_rejected",
                logging.WARNING,
                site=site,
                reason="another_owner_holds_lease",
            )
            raise RuntimeError("another user owns this marketplace login validation")
        obs.event("login_path_saved_pending", logging.INFO, site=site, version=version)
        return version

    def mark_relearning(self, site: str, *, owner_id: str, reason: str = "path_mismatch") -> bool:
        claimed = self.store.claim_metadata(
            site,
            owner_id=owner_id,
            login_state_reason=str(reason)[:160],
        )
        obs.event(
            "login_path_relearning_claim",
            logging.INFO if claimed else logging.WARNING,
            site=site,
            claimed=claimed,
            reason=str(reason)[:120],
        )
        return claimed

    def mark_manual_only(self, site: str, *, reason: str, owner_id: str | None = None) -> None:
        """Disable shared automation and require each user to authenticate manually."""
        metadata = self.store.metadata(site)
        current_owner = str(metadata.get("relogin_owner") or "")
        if owner_id is not None and current_owner and current_owner != str(owner_id):
            return
        self.store.update_metadata(
            site,
            login_state="manual_only",
            login_state_detector=DETECTOR_VERSION,
            login_state_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            relogin_owner="",
            relogin_started_at="",
            pending_version=None,
            pending_owner="",
            login_state_reason=str(reason)[:160],
        )
        obs.event(
            "login_path_state_changed",
            logging.WARNING,
            site=site,
            state="manual_only",
            reason=str(reason)[:120],
        )

    def mark_paused(self, site: str, *, reason: str, owner_id: str | None = None) -> None:
        metadata = self.store.metadata(site)
        current_owner = str(metadata.get("relogin_owner") or "")
        if owner_id is not None and current_owner and current_owner != str(owner_id):
            return
        self.store.update_metadata(
            site,
            login_state="paused",
            relogin_owner="",
            relogin_started_at="",
            login_state_reason=str(reason)[:160],
        )
        obs.event(
            "login_path_state_changed",
            logging.WARNING,
            site=site,
            state="paused",
            reason=str(reason)[:120],
        )

    def mark_ready(self, site: str, *, version: int | None = None) -> None:
        self.store.update_metadata(
            site,
            login_state="ready",
            relogin_owner="",
            relogin_started_at="",
            login_state_reason="",
            pending_version=None,
            pending_owner="",
            validated_version=version,
        )
        obs.event("login_path_state_changed", logging.INFO, site=site, state="ready", version=version)

    def stored(self, site: str) -> tuple[int, LoginPath] | None:
        """The shared path, unless it is globally paused or needs a refresh."""
        state = self.state(site)
        if state["login_state"] in {"paused", "relearning", "manual_only"}:
            return None
        active = self.store.active(site)
        if active is None:
            return None
        version, path = active
        stats = self.store.stats(site, version)
        if int(stats.get("streak", 0)) >= RELEARN_AFTER:
            return None
        return active

    def new_session(
        self,
        *,
        site: str,
        base_url: str,
        login_url: str,
        llm: Any | None,
        user_agent: str = "",
        hint: str = "",
        force_learn: bool = False,
    ) -> tuple[LoginSession, int | None]:
        """(session, stored_version); force_learn bypasses the shared path after drift."""
        state = self.state(site)
        pending = self.pending(site) if not force_learn else None
        if pending is not None and state.get("login_state") in {"paused", "relearning", "unlearned"}:
            selected = pending
        elif (
            force_learn
            and state.get("login_state") == "relearning"
            and state.get("login_state_reason") == "initial_login_learning"
            and self.store.active(site) is None
        ):
            # Custom-site registration already discovered the public login methods.
            # Use that route as an inactive seed; the first real user must still prove it.
            seed = self.registered_profile(site)
            selected = (None, seed) if seed is not None else None
        else:
            selected = None if force_learn else self.stored(site)
        path = selected[1] if selected else None
        if path is not None:
            login_url = urljoin(base_url, path.login_path)
        if pending is not None and selected is pending:
            route_source = "pending"
        elif selected and selected[0] is None:
            route_source = "registered_seed"
        elif selected:
            route_source = "shared_verified"
        else:
            route_source = "live_ai_discovery"
        obs.event(
            "login_session_route_selected",
            logging.INFO,
            site=site,
            force_learn=force_learn,
            login_state=state.get("login_state"),
            route_source=route_source,
            route_version=selected[0] if selected else None,
            has_path=path is not None,
        )
        return (
            LoginSession(
                site=site,
                base_url=base_url,
                login_url=login_url,
                path=path,
                llm=llm,
                user_agent=user_agent,
                hint=hint,
            ),
            selected[0] if selected else None,
        )

    def record(
        self,
        site: str,
        version: int | None,
        session: LoginSession,
        outcome: LoginOutcome,
        *,
        owner_id: str | None = None,
    ) -> None:
        """Remember what happened: save proven paths, count structural breakage of stored ones."""
        obs.event(
            "login_validation_outcome",
            logging.INFO if outcome.status == "ok" else logging.WARNING,
            site=site,
            status=outcome.status,
            route_version=version,
            learned_live=session.learned_live,
            has_path=outcome.path is not None,
        )
        if outcome.status == "ok" and outcome.path is not None:
            metadata = self.store.metadata(site)
            pending_version = metadata.get("pending_version")
            if pending_version is not None and int(pending_version) == int(version or -1):
                provisional = self.store.get_version(site, int(pending_version))
                pending_owner = str(metadata.get("pending_owner") or "")
                if owner_id is not None and pending_owner != str(owner_id):
                    return
                if provisional is not None and provisional[1].fingerprint() == outcome.path.fingerprint():
                    activated = (
                        self.store.activate_provisional(
                            site, int(pending_version), owner_id=str(owner_id or pending_owner)
                        )
                        if owner_id is not None
                        else self.store.activate(site, int(pending_version))
                    )
                    if not activated:
                        return
                    new = int(pending_version)
                else:
                    new = self.store.save_new(site, outcome.path, activate=True)
                self.store.record(site, new, True)
                self.mark_ready(site, version=new)
                obs.event("login_path_saved", site=site, version=new, method=outcome.path.method)
            elif version is None or session.learned_live:
                relearn = self.store.active(site) is not None
                if relearn:
                    self.store.mark_relearn(site)
                new = self.store.save_new(
                    site, outcome.path.model_copy(update={"origin": "relearned" if relearn else "learned"})
                )
                self.store.record(site, new, True)
                self.mark_ready(site, version=new)
                obs.event("login_path_saved", site=site, version=new, method=outcome.path.method)
            else:
                self.store.record(site, version, True)
                self.mark_ready(site, version=version)
        elif outcome.status == "structural" and version is not None:
            streak = self.store.record(site, version, False)
            obs.event("login_path_broken", site=site, version=version, streak=streak)
        # bad_login / captcha / transient are about the user or the site, never about the path


_manager: dict[str, LoginPathManager] = {}


def get_login_manager(data_dir: str = "data") -> LoginPathManager:
    if data_dir not in _manager:
        _manager[data_dir] = LoginPathManager(
            PlaybookStore(Path(data_dir) / "sitepaths", suffix=".login", parser=parse_login_path)
        )
    return _manager[data_dir]


def site_login_target(site: str) -> tuple[str, str]:
    """(base_url, absolute login url) for a registered site, from its config.yaml."""
    from ..sources import get_source_class
    from ..sources.html_market import load_yaml_settings

    cls = get_source_class(site)
    defaults = getattr(cls, "default_settings", None)
    settings = (
        defaults
        if isinstance(defaults, dict)
        else load_yaml_settings(getattr(cls, "config_file", Path("config.yaml")))
    )
    base_url = str(settings.get("base_url") or getattr(cls, "default_base_url", "") or "").rstrip("/")
    auth = settings.get("auth") or {}
    path = str(auth.get("login_url") or auth.get("login_path") or "/login")
    return base_url, urljoin(base_url + "/", path.lstrip("/")) if not path.startswith("http") else path
