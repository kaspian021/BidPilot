"""Shared login paths: reuse what a previous user proved, learn only when nothing is stored."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from .. import obs
from .login_catalog import LoginMethodCatalog, LoginMethodSummary, parse_login_catalog
from .login_runner import LoginOutcome, LoginSession
from .login_schema import LoginMethodOption, LoginPath, parse_login_path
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

    def _method_store(self, site: str, method_id: str) -> PlaybookStore:
        """Return an isolated version store for exactly one site/method pair."""
        if (
            not method_id
            or len(method_id) > 32
            or not all(char.isalnum() or char in "_-" for char in method_id)
        ):
            raise ValueError("invalid login method id")
        return PlaybookStore(
            self.store.root / "methods",
            suffix=f".{method_id}.login",
            parser=parse_login_path,
        )

    def catalog(self, site: str, *, migrate_legacy: bool = False) -> LoginMethodCatalog | None:
        """Load the shared method inventory; migrate legacy paths only for the new wizard."""
        metadata = self.store.metadata(site)
        raw = metadata.get("login_method_catalog")
        if isinstance(raw, dict):
            try:
                return parse_login_catalog(raw, site=site)
            except Exception:
                log.warning("[LOGIN_CATALOG] invalid stored catalogue site=%s", site)
        if not migrate_legacy:
            return None
        legacy_metadata = self.store.metadata(site)
        if str(legacy_metadata.get("login_state") or "") in {
            "paused",
            "manual_only",
            "relearning",
        }:
            return None
        legacy = self.store.active(site)
        if legacy is None:
            return None
        legacy_version, path = legacy
        if int(self.store.stats(site, legacy_version).get("streak", 0)) >= RELEARN_AFTER:
            return None
        # Older multi-method paths did not retain independent tab selectors. Re-discover
        # their catalogue rather than pretending every alternative is currently selectable.
        if len(path.methods) > 1:
            return None
        summaries: list[LoginMethodSummary] = []
        routes: list[tuple[str, LoginPath]] = []
        if path.methods:
            for option in path.methods:
                summaries.append(
                    LoginMethodSummary(
                        id=option.id,
                        label=option.label,
                        description=option.description,
                    )
                )
                routes.append(
                    (
                        option.id,
                        path.model_copy(
                            update={
                                "phases": option.phases,
                                "methods": [option],
                                "active_method_id": option.id,
                                "logged_in_markers": option.logged_in_markers,
                                "user_note": option.user_note,
                                "expects_more": option.expects_more,
                            }
                        ),
                    )
                )
        else:
            method_id = path.active_method_id or path.method.replace("+", "_")
            label = "ورود با کد یک‌بارمصرف" if "otp" in method_id else "ورود با نام کاربری و رمز"
            option = LoginMethodOption(
                id=method_id,
                label=label,
                phases=path.phases,
                logged_in_markers=path.logged_in_markers,
                user_note=path.user_note,
                expects_more=path.expects_more,
            )
            summaries.append(LoginMethodSummary(id=method_id, label=label))
            routes.append(
                (
                    method_id,
                    path.model_copy(update={"methods": [option], "active_method_id": method_id}),
                )
            )
        if not summaries:
            return None
        catalog = LoginMethodCatalog(
            site=site,
            login_path=path.login_path,
            methods=summaries,
            recommended_method_id=summaries[0].id,
            recommendation_reason="روش تأییدشدهٔ قبلی سایت",
        )
        for method_id, route in routes:
            route_store = self._method_store(site, method_id)
            if route_store.active(site) is None:
                version = route_store.save_new(site, route, activate=True)
                route_store.record(site, version, True)
        self.save_catalog(site, catalog)
        obs.event(
            "login_method_catalog_migrated",
            logging.INFO,
            site=site,
            method_count=len(catalog.methods),
        )
        return catalog

    def save_catalog(
        self,
        site: str,
        catalog: LoginMethodCatalog,
        *,
        owner_id: str | None = None,
    ) -> None:
        """Persist the site-wide list independently from all executable method routes."""
        metadata = self.store.metadata(site)
        current_owner = str(metadata.get("relogin_owner") or "")
        if owner_id is not None and current_owner and current_owner != str(owner_id):
            raise RuntimeError("another user owns the site catalogue discovery lease")
        self.store.update_metadata(
            site,
            login_method_catalog=catalog.model_dump(mode="json"),
            login_catalog_updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            login_state="ready",
            relogin_owner="",
            relogin_started_at="",
            login_state_reason="",
        )
        obs.event(
            "login_method_catalog_saved",
            logging.INFO,
            site=site,
            method_count=len(catalog.methods),
            recommended_method_id=catalog.recommended_method_id,
        )

    def stored_method(self, site: str, method_id: str) -> tuple[int, LoginPath] | None:
        """Return only a previously proven route for this exact login method."""
        try:
            store = self._method_store(site, method_id)
            metadata = store.metadata(site)
            if metadata.get("login_state") in {"paused", "manual_only", "relearning"}:
                return None
            active = store.active(site)
            if active is None:
                return None
            version, path = active
            if int(store.stats(site, version).get("streak", 0)) >= RELEARN_AFTER:
                return None
            if path.active_method_id != method_id:
                return None
            return active
        except Exception:
            return None

    def method_routes(self, site: str) -> dict[str, tuple[int, LoginPath]]:
        catalog = self.catalog(site)
        if catalog is None:
            return {}
        return {
            method.id: route
            for method in catalog.methods
            if (route := self.stored_method(site, method.id)) is not None
        }

    def method_state(self, site: str, method_id: str) -> str:
        """Return this method's shared route status, expiring stale manual-only verdicts."""
        store = self._method_store(site, method_id)
        metadata = store.metadata(site)
        status = str(metadata.get("login_state") or ("ready" if store.active(site) else "unlearned"))
        if status == "manual_only" and self._manual_only_stale(metadata):
            store.update_metadata(
                site,
                login_state="paused" if store.active(site) else "unlearned",
                login_state_reason="manual_only_verdict_expired",
            )
            return "paused" if store.active(site) else "unlearned"
        return status

    def claim_method_learning(
        self, site: str, method_id: str, *, owner_id: str, reason: str = "method_route_learning"
    ) -> bool:
        """Take an exclusive lease for one method without blocking other methods on the site."""
        if self.method_state(site, method_id) == "manual_only":
            return False
        store = self._method_store(site, method_id)
        claimed = store.claim_metadata(
            site,
            owner_id=owner_id,
            login_state_reason=str(reason)[:160],
        )
        obs.event(
            "login_method_learning_claim",
            logging.INFO if claimed else logging.WARNING,
            site=site,
            method_id=method_id,
            claimed=claimed,
            reason=str(reason)[:120],
        )
        return claimed

    def release_method_learning(
        self,
        site: str,
        method_id: str,
        *,
        owner_id: str,
        reason: str = "method_learning_not_proven",
        status: str | None = None,
    ) -> None:
        """Release this user's method lease; keep a previously active but broken route paused."""
        store = self._method_store(site, method_id)
        metadata = store.metadata(site)
        if str(metadata.get("relogin_owner") or "") != str(owner_id):
            return
        active = store.active(site)
        next_status = status or ("paused" if active is not None else "unlearned")
        store.update_metadata(
            site,
            login_state=next_status,
            relogin_owner="",
            relogin_started_at="",
            login_state_reason=str(reason)[:160],
        )
        obs.event(
            "login_method_learning_released",
            logging.INFO,
            site=site,
            method_id=method_id,
            state=next_status,
        )

    def record_method(
        self,
        site: str,
        method_id: str,
        version: int | None,
        session: LoginSession,
        outcome: LoginOutcome,
        *,
        owner_id: str | None = None,
    ) -> bool:
        """Record outcomes against one method; successful routes are shared only after proof."""
        if not method_id or (outcome.path is not None and outcome.path.active_method_id != method_id):
            return False
        store = self._method_store(site, method_id)
        metadata = store.metadata(site)
        current_owner = str(metadata.get("relogin_owner") or "")
        if current_owner and (owner_id is None or current_owner != str(owner_id)):
            return False
        if outcome.status == "ok" and outcome.path is not None:
            if version is not None and not session.learned_live:
                new_version = version
            else:
                new_version = store.save_new(site, outcome.path, activate=True)
            store.record(site, new_version, True)
            store.update_metadata(
                site,
                login_state="ready",
                relogin_owner="",
                relogin_started_at="",
                login_state_reason="",
            )
            obs.event(
                "login_method_route_verified",
                logging.INFO,
                site=site,
                method_id=method_id,
                version=new_version,
            )
            return True
        elif outcome.status == "structural" and version is not None:
            streak = store.record(site, version, False)
            if streak >= RELEARN_AFTER:
                store.update_metadata(
                    site,
                    login_state="paused",
                    relogin_owner="",
                    relogin_started_at="",
                    login_state_reason="repeated_structural_mismatch",
                )
            obs.event(
                "login_method_route_broken",
                logging.WARNING,
                site=site,
                method_id=method_id,
                version=version,
                streak=streak,
            )
            return True
        return False

    def mark_method_manual_only(
        self, site: str, method_id: str, *, reason: str, owner_id: str | None = None
    ) -> None:
        store = self._method_store(site, method_id)
        metadata = store.metadata(site)
        current_owner = str(metadata.get("relogin_owner") or "")
        if owner_id is not None and current_owner and current_owner != str(owner_id):
            return
        store.update_metadata(
            site,
            login_state="manual_only",
            login_state_detector=DETECTOR_VERSION,
            login_state_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            login_state_reason=str(reason)[:160],
            relogin_owner="",
            relogin_started_at="",
        )

    def state(self, site: str) -> dict[str, Any]:
        """Site catalogue status; route readiness is evaluated independently per method."""
        metadata = self.store.metadata(site)
        catalog = self.catalog(site)
        active = self.store.active(site)
        routes = self.method_routes(site) if catalog is not None else {}
        has_path = bool(routes) if catalog is not None else active is not None
        status = (
            "ready"
            if catalog is not None
            else str(metadata.get("login_state") or ("ready" if active else "unlearned"))
        )
        if catalog is None and active is None and status == "ready":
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
        if catalog is None and active is not None and status == "ready":
            stats = self.store.stats(site, active[0])
            if int(stats.get("streak", 0)) >= RELEARN_AFTER:
                # Repeated structural mismatches pause the shared route even when
                # the daily re-analysis quota has been reached.
                status = "paused"
        return {
            **metadata,
            "login_state": status,
            "relogin_owner": "" if status == "paused" else str(metadata.get("relogin_owner") or ""),
            "has_path": has_path,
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
        """Whether the marketplace is registered and can use the live DOM login engine.

        Login selectors are discovered from the current page for each attempt, so
        a global per-site selector playbook is no longer a prerequisite. The
        user's own session is still independently verified by the site adapter.
        """
        site = str(site or "").strip().lower()
        if not site:
            return False
        if site == "mock":
            return True
        try:
            from ..sources import get_source_class

            get_source_class(site)
            return True
        except Exception:  # noqa: BLE001 - retain compatibility for standalone legacy playbooks
            state = self.state(site)
            if state.get("login_state") == "manual_only":
                return True
            if self.catalog(site) is not None:
                return bool(self.method_routes(site))
            return bool(
                state.get("has_path")
                and state.get("login_state") == "ready"
                and self.stored(site) is not None
            )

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
                "login_path_pending_rejected", logging.WARNING, site=site, reason="another_owner_holds_lease"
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
            "login_path_state_changed", logging.WARNING, site=site, state="paused", reason=str(reason)[:120]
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

    def stored(self, site: str, method_id: str | None = None) -> tuple[int, LoginPath] | None:
        """A verified route, optionally constrained to one exact login method."""
        if method_id:
            return self.stored_method(site, method_id)
        catalog = self.catalog(site)
        if catalog is not None:
            for method in catalog.methods:
                route = self.stored_method(site, method.id)
                if route is not None:
                    return route
            return None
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
        catalog_mode: bool = False,
    ) -> tuple[LoginSession, int | None]:
        """Create either the new catalogue-first flow or the legacy single-route session."""
        if catalog_mode:
            # Adaptive mode deliberately has no per-site selector playbook and no
            # per-method route files. The browser discovers the live form on every
            # attempt, which handles dynamic IDs and newly-added sites safely.
            obs.event(
                "login_runtime_session_created",
                logging.INFO,
                site=site,
                route_source="live_dom",
                llm_used=False,
                persisted_route_files=False,
            )
            return (
                LoginSession(
                    site=site,
                    base_url=base_url,
                    login_url=login_url,
                    path=None,
                    llm=None,
                    user_agent=user_agent,
                    hint=hint,
                    catalog_mode=True,
                    catalog=None,
                    method_routes={},
                ),
                None,
            )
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
        obs.event(
            "login_session_route_selected",
            logging.INFO,
            site=site,
            force_learn=force_learn,
            login_state=state.get("login_state"),
            route_source=(
                "pending"
                if pending is not None and selected is pending
                else "registered_seed"
                if selected and selected[0] is None
                else "shared_verified"
                if selected
                else "live_ai_discovery"
            ),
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
