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
