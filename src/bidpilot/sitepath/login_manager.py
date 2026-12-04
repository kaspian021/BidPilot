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

    def is_available(self, site: str) -> bool:
        state = self.state(site)
        return bool(
            state["has_path"]
            and state["login_state"] == "ready"
            and self.stored(site) is not None
        )

    def mark_relearning(self, site: str, *, owner_id: str, reason: str = "path_mismatch") -> None:
        self.store.update_metadata(
            site,
            login_state="relearning",
            relogin_owner=str(owner_id),
            relogin_started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            login_state_reason=str(reason)[:160],
        )

    def mark_paused(self, site: str, *, reason: str) -> None:
        self.store.update_metadata(
            site,
            login_state="paused",
            relogin_owner="",
            relogin_started_at="",
            login_state_reason=str(reason)[:160],
        )

    def mark_ready(self, site: str, *, version: int | None = None) -> None:
        self.store.update_metadata(
            site,
            login_state="ready",
            relogin_owner="",
            relogin_started_at="",
            login_state_reason="",
            validated_version=version,
        )

    def stored(self, site: str) -> tuple[int, LoginPath] | None:
        """The shared path, unless it is globally paused or needs a refresh."""
        state = self.state(site)
        if state["login_state"] in {"paused", "relearning"}:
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
        active = None if force_learn else self.stored(site)
        path = active[1] if active else None
        if path is not None:
            login_url = urljoin(base_url, path.login_path)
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
            active[0] if active else None,
        )

    def record(self, site: str, version: int | None, session: LoginSession, outcome: LoginOutcome) -> None:
        """Remember what happened: save proven paths, count structural breakage of stored ones."""
        if outcome.status == "ok" and outcome.path is not None:
            if version is None or session.learned_live:
                relearn = self.store.active(site) is not None  # a stored path that kept failing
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
