"""Shared, versioned, crash-safe storage of site paths (one JSON file per site).

Stored under ``<data_dir>/sitepaths`` — it holds *site* knowledge only (no users,
no secrets), so it is kept even when admin logging is switched off.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .schema import Playbook, PlaybookError, parse_playbook

_KEEP_VERSIONS = 5
_lock = threading.RLock()


def _today() -> str:
    # Iran has no DST since 2022: fixed UTC+3:30 keeps "daily" aligned with the site's day.
    return (datetime.now(timezone.utc) + timedelta(hours=3, minutes=30)).strftime("%Y-%m-%d")


class PlaybookStore:
    def __init__(
        self,
        root: str | Path = "data/sitepaths",
        *,
        suffix: str = "",
        parser: Callable[..., Any] = parse_playbook,
    ) -> None:
        """``suffix``/``parser`` let the same store keep another kind of path (e.g. login)."""
        self.root = Path(root)
        self.suffix = suffix
        self._parse = parser

    # ------------------------------------------------------------- file i/o
    def _file(self, site: str) -> Path:
        safe = "".join(c for c in site.lower() if c.isalnum() or c in "-_")[:40] or "site"
        return self.root / f"{safe}{self.suffix}.json"

    def _load(self, site: str) -> dict[str, Any]:
        path = self._file(site)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("versions"), list):
                return data
        except (OSError, ValueError):
            pass
        return {"site": site, "active": None, "versions": [], "relearn": {"day": "", "count": 0}}

    def _save(self, site: str, data: dict[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.root, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self._file(site))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    # ------------------------------------------------------- bad selectors
    #: Selectors that failed a live learning round for this site (they left the
    #: project page, or matched several elements). Keeping them stops the next
    #: run from repeating the same costly mistake.
    def bad_selectors(self, site: str) -> list[str]:
        with _lock:
            items = self._load(site).get("bad_selectors")
            if not isinstance(items, list):
                return []
            return [
                str(item.get("selector"))
                for item in items
                if isinstance(item, dict) and str(item.get("selector") or "").strip()
            ][-20:]

    def add_bad_selector(self, site: str, selector: str, reason: str = "") -> None:
        value = str(selector or "").strip()
        if not value:
            return
        with _lock:
            data = self._load(site)
            items = data.get("bad_selectors")
            if not isinstance(items, list):
                items = []
            if any(isinstance(item, dict) and item.get("selector") == value for item in items):
                return
            items.append(
                {
                    "selector": value[:200],
                    "reason": str(reason)[:160],
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }
            )
            data["bad_selectors"] = items[-20:]
            self._save(site, data)

    def metadata(self, site: str) -> dict[str, Any]:
        """Return site-level operational metadata (never credentials or user state)."""
        with _lock:
            data = self._load(site)
            value = data.get("metadata")
            return dict(value) if isinstance(value, dict) else {}

    def update_metadata(self, site: str, **values: Any) -> dict[str, Any]:
        """Atomically update site-level state while preserving path versions."""
        with _lock:
            data = self._load(site)
            metadata = data.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
            metadata.update(values)
            data["metadata"] = metadata
            self._save(site, data)
            return dict(metadata)

    def claim_metadata(self, site: str, *, owner_id: str, lease_minutes: int = 10, **values: Any) -> bool:
        """Claim a shared site operation without stealing another live user's lease."""
        with _lock:
            data = self._load(site)
            metadata = data.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
            now = datetime.now(timezone.utc)
            if str(metadata.get("login_state") or "") == "relearning":
                owner = str(metadata.get("relogin_owner") or "")
                started_raw = str(metadata.get("relogin_started_at") or "")
                expired = True
                try:
                    started = datetime.fromisoformat(started_raw)
                    if started.tzinfo is None:
                        started = started.replace(tzinfo=timezone.utc)
                    expired = now - started > timedelta(minutes=lease_minutes)
                except ValueError:
                    expired = True
                if owner and owner != str(owner_id) and not expired:
                    return False
            metadata.update(values)
            metadata["login_state"] = "relearning"
            metadata["relogin_owner"] = str(owner_id)
            metadata["relogin_started_at"] = now.isoformat(timespec="seconds")
            data["metadata"] = metadata
            self._save(site, data)
            return True

    def save_provisional(
        self, site: str, playbook: Any, *, owner_id: str, lease_minutes: int = 10
    ) -> int | None:
        """Atomically save an inactive login path under the exclusive validation lease."""
        with _lock:
            data = self._load(site)
            metadata = data.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
            now = datetime.now(timezone.utc)
            if str(metadata.get("login_state") or "") == "relearning":
                owner = str(metadata.get("relogin_owner") or "")
                started_raw = str(metadata.get("relogin_started_at") or "")
                expired = True
                try:
                    started = datetime.fromisoformat(started_raw)
                    if started.tzinfo is None:
                        started = started.replace(tzinfo=timezone.utc)
                    expired = now - started > timedelta(minutes=lease_minutes)
                except ValueError:
                    expired = True
                if owner and owner != str(owner_id) and not expired:
                    return None
            pending = self._entry(data, metadata.get("pending_version"))
            if pending:
                try:
                    existing = self._parse(pending["playbook"], site=site)
                except (PlaybookError, KeyError, TypeError, ValueError):
                    existing = None
            else:
                existing = None
            if existing is not None and existing.fingerprint() == playbook.fingerprint():
                version = int(pending["version"])
            else:
                next_version = max((int(e.get("version", 0)) for e in data["versions"]), default=0) + 1
                data["versions"].append(
                    {
                        "version": next_version,
                        "playbook": json.loads(playbook.model_dump_json()),
                        "fingerprint": playbook.fingerprint(),
                        "stats": {"ok": 0, "fail": 0, "streak": 0, "last_ok": None, "last_fail": None},
                        "previous": data.get("active"),
                    }
                )
                version = next_version
            keep = {data.get("active"), version}
            active_entry = self._entry(data, data.get("active"))
            if active_entry and active_entry.get("previous") is not None:
                keep.add(active_entry["previous"])
            ordered = sorted(data["versions"], key=lambda e: e["version"])
            while len(ordered) > _KEEP_VERSIONS:
                victim = next((e for e in ordered if e["version"] not in keep), None)
                if victim is None:
                    break
                ordered.remove(victim)
            data["versions"] = ordered
            metadata.update(
                {
                    "login_state": "relearning",
                    "relogin_owner": str(owner_id),
                    "relogin_started_at": now.isoformat(timespec="seconds"),
                    "pending_version": version,
                    "pending_owner": str(owner_id),
                    "login_state_reason": "awaiting_first_proven_login",
                }
            )
            data["metadata"] = metadata
            self._save(site, data)
            return version

    def get_version(self, site: str, version: int | None) -> tuple[int, Any] | None:
        """Load a validated historical or provisional path without making it active."""
        if version is None:
            return None
        with _lock:
            data = self._load(site)
            entry = self._entry(data, version)
            if not entry:
                return None
            try:
                return int(entry["version"]), self._parse(entry["playbook"], site=site)
            except (PlaybookError, KeyError, TypeError, ValueError):
                return None

    def activate(self, site: str, version: int) -> bool:
        """Atomically promote a previously validated provisional path."""
        with _lock:
            data = self._load(site)
            if not self._entry(data, version):
                return False
            data["active"] = int(version)
            self._save(site, data)
            return True

    def activate_provisional(self, site: str, version: int, *, owner_id: str) -> bool:
        """Promote a draft only for its current validator, clearing the global pause atomically."""
        with _lock:
            data = self._load(site)
            metadata = data.get("metadata")
            if not isinstance(metadata, dict):
                return False
            if (
                str(metadata.get("login_state") or "") != "relearning"
                or str(metadata.get("relogin_owner") or "") != str(owner_id)
                or int(metadata.get("pending_version") or -1) != int(version)
                or str(metadata.get("pending_owner") or "") != str(owner_id)
                or self._entry(data, version) is None
            ):
                return False
            data["active"] = int(version)
            metadata.update(
                {
                    "login_state": "ready",
                    "relogin_owner": "",
                    "relogin_started_at": "",
                    "pending_version": None,
                    "pending_owner": "",
                    "login_state_reason": "",
                    "validated_version": int(version),
                }
            )
            data["metadata"] = metadata
            self._save(site, data)
            return True

    # --------------------------------------------------------------- reading
    def _entry(self, data: dict[str, Any], version: int | None) -> dict[str, Any] | None:
        for entry in data["versions"]:
            if entry.get("version") == version:
                return entry
        return None

    def active(self, site: str) -> tuple[int, Playbook] | None:
        """The playbook currently in use, or ``None`` (also if the stored one is corrupt)."""
        with _lock:
            data = self._load(site)
            entry = self._entry(data, data.get("active"))
            if not entry:
                return None
            try:
                return int(entry["version"]), self._parse(entry["playbook"], site=site)
            except (PlaybookError, KeyError, TypeError, ValueError):
                return None

    def stats(self, site: str, version: int | None = None) -> dict[str, Any]:
        with _lock:
            data = self._load(site)
            entry = self._entry(data, version if version is not None else data.get("active"))
            return dict(entry.get("stats", {})) if entry else {}

    def sites(self) -> list[str]:
        if not self.root.exists():
            return []
        names = []
        for p in self.root.glob(f"*{self.suffix}.json"):
            stem = p.stem[: -len(self.suffix)] if self.suffix else p.stem
            if not self.suffix and "." in p.stem:
                continue  # another kind's file (e.g. ponisha.login.json)
            names.append(stem)
        return sorted(names)

    # --------------------------------------------------------------- writing
    def save_new(self, site: str, playbook: Any, *, activate: bool = True) -> int:
        """Store a validated playbook as a new version and (by default) make it active."""
        with _lock:
            data = self._load(site)
            next_version = max((e.get("version", 0) for e in data["versions"]), default=0) + 1
            data["versions"].append(
                {
                    "version": next_version,
                    "playbook": json.loads(playbook.model_dump_json()),
                    "fingerprint": playbook.fingerprint(),
                    "stats": {"ok": 0, "fail": 0, "streak": 0, "last_ok": None, "last_fail": None},
                    "previous": data.get("active"),
                }
            )
            if activate:
                data["active"] = next_version
            # keep the active one, its parent, and the newest few
            keep = {data.get("active")} | {
                e.get("previous") for e in data["versions"] if e.get("version") == data.get("active")
            }
            ordered = sorted(data["versions"], key=lambda e: e["version"])
            while len(ordered) > _KEEP_VERSIONS:
                victim = next((e for e in ordered if e["version"] not in keep), None)
                if victim is None:
                    break
                ordered.remove(victim)
            data["versions"] = ordered
            self._save(site, data)
            return next_version

    def save_candidate(self, site: str, playbook: Any, *, owner_id: str = "") -> int | None:
        """Store an inactive candidate that only its learner may validate."""
        with _lock:
            data = self._load(site)
            pending_version = data.get("bid_pending_version")
            existing = self._entry(data, pending_version)
            pending_owner = str(data.get("bid_pending_owner") or "")
            if existing:
                if pending_owner != str(owner_id or ""):
                    # Never replace another user's unverified route candidate.
                    return None
                try:
                    parsed = self._parse(existing["playbook"], site=site)
                except (PlaybookError, KeyError, TypeError, ValueError):
                    parsed = None
                if parsed is not None and parsed.fingerprint() == playbook.fingerprint():
                    return int(existing["version"])
                if int(existing.get("version", -1)) != int(data.get("active") or -2):
                    data["versions"].remove(existing)
            next_version = max((int(e.get("version", 0)) for e in data["versions"]), default=0) + 1
            data["versions"].append(
                {
                    "version": next_version,
                    "playbook": json.loads(playbook.model_dump_json()),
                    "fingerprint": playbook.fingerprint(),
                    "stats": {"ok": 0, "fail": 0, "streak": 0, "last_ok": None, "last_fail": None},
                    "previous": data.get("active"),
                }
            )
            data["bid_pending_version"] = next_version
            data["bid_pending_owner"] = str(owner_id or "")
            keep = {data.get("active"), next_version}
            ordered = sorted(data["versions"], key=lambda e: e["version"])
            while len(ordered) > _KEEP_VERSIONS:
                victim = next((e for e in ordered if e["version"] not in keep), None)
                if victim is None:
                    break
                ordered.remove(victim)
            data["versions"] = ordered
            self._save(site, data)
            return next_version

    def pending_candidate(self, site: str, *, owner_id: str | None = None) -> tuple[int, Any] | None:
        """Load the unverified candidate only for its originating user."""
        with _lock:
            data = self._load(site)
            version = data.get("bid_pending_version")
            if owner_id is not None and str(data.get("bid_pending_owner") or "") != str(owner_id):
                return None
            entry = self._entry(data, version)
            if not entry:
                return None
            try:
                return int(entry["version"]), self._parse(entry["playbook"], site=site)
            except (PlaybookError, KeyError, TypeError, ValueError):
                return None

    def has_pending_candidate(self, site: str) -> bool:
        """Whether a site has any unverified candidate, regardless of owner."""
        with _lock:
            data = self._load(site)
            return self._entry(data, data.get("bid_pending_version")) is not None

    def activate_candidate(
        self, site: str, version: int, *, expected_active: int | None = None, owner_id: str | None = None
    ) -> bool:
        """Promote an inactive candidate only after an actual submission is confirmed."""
        with _lock:
            data = self._load(site)
            if int(data.get("bid_pending_version") or -1) != int(version):
                return False
            if owner_id is not None and str(data.get("bid_pending_owner") or "") != str(owner_id):
                return False
            if data.get("active") != expected_active:
                return False
            if self._entry(data, version) is None:
                return False
            data["active"] = int(version)
            data["bid_pending_version"] = None
            data.pop("bid_pending_owner", None)
            self._save(site, data)
            return True

    def discard_candidate(self, site: str, version: int, *, owner_id: str | None = None) -> bool:
        """Drop a candidate proven structurally broken; leave the active path intact."""
        with _lock:
            data = self._load(site)
            if int(data.get("bid_pending_version") or -1) != int(version):
                return False
            if owner_id is not None and str(data.get("bid_pending_owner") or "") != str(owner_id):
                return False
            data["bid_pending_version"] = None
            data.pop("bid_pending_owner", None)
            if data.get("active") != int(version):
                entry = self._entry(data, version)
                if entry:
                    data["versions"].remove(entry)
            self._save(site, data)
            return True

    def record(self, site: str, version: int, ok: bool) -> int:
        """Count one run of ``version``; returns the current consecutive-failure streak."""
        with _lock:
            data = self._load(site)
            entry = self._entry(data, version)
            if not entry:
                return 0
            stats = entry.setdefault("stats", {"ok": 0, "fail": 0, "streak": 0})
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if ok:
                stats["ok"] = int(stats.get("ok", 0)) + 1
                stats["streak"] = 0
                stats["last_ok"] = now
            else:
                stats["fail"] = int(stats.get("fail", 0)) + 1
                stats["streak"] = int(stats.get("streak", 0)) + 1
                stats["last_fail"] = now
            self._save(site, data)
            return int(stats["streak"])

    def can_relearn(self, site: str, daily_cap: int = 2) -> bool:
        with _lock:
            relearn = self._load(site).get("relearn", {})
            return relearn.get("day") != _today() or int(relearn.get("count", 0)) < daily_cap

    def mark_relearn(self, site: str) -> None:
        with _lock:
            data = self._load(site)
            relearn = data.get("relearn", {})
            if relearn.get("day") != _today():
                relearn = {"day": _today(), "count": 0}
            relearn["count"] = int(relearn.get("count", 0)) + 1
            data["relearn"] = relearn
            self._save(site, data)

    def rollback(self, site: str) -> int | None:
        """Re-activate the previous version (used when a re-learned path is worse)."""
        with _lock:
            data = self._load(site)
            entry = self._entry(data, data.get("active"))
            prev = entry.get("previous") if entry else None
            if prev is None or not self._entry(data, prev):
                return None
            data["active"] = prev
            self._save(site, data)
            return int(prev)
