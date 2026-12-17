"""What the bot has learned about *where* a site keeps its projects — shared by every user.

The proposal form is stored as a playbook (``store.py``). This is the other half of the path:
which list page to open after login, where the budget is printed and in which currency. It is
learned once by whoever connects the site first, becomes a *start point* for everyone's
discovery (the agent still reads the page, so a stale route can never mislead it), and is
marked ``verified`` after the marketplace confirms a real proposal.

Nothing personal is stored: query parameters that look like an account id (for example
``filterSkillsByUserId=4277243``) are dropped before saving.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

_lock = threading.RLock()

#: parameter names that identify the account, whatever the site calls them
_PERSONAL_NAME = re.compile(r"user|member|account|profile|owner|freelancer|token|session|uid", re.I)
_BUDGET_WHERE = {"listing", "detail", "none"}


def sanitize_list_url(url: str) -> tuple[str, list[str]]:
    """(path + non-personal query, names of the personal parameters that were removed)."""
    parts = urlsplit(url)
    keep: list[tuple[str, str]] = []
    dropped: list[str] = []
    for name, value in parse_qsl(parts.query, keep_blank_values=True):
        if _PERSONAL_NAME.search(name) or re.fullmatch(r"\d{6,}", value):
            dropped.append(name)
        else:
            keep.append((name, value))
    path = parts.path or "/"
    return (f"{path}?{urlencode(keep)}" if keep else path), dropped


@dataclass
class RouteProfile:
    site: str
    list_path: str
    budget_where: str = "detail"  # listing | detail | none
    currency: str = "toman"
    currency_assumed: bool = True
    personal_params: list[str] = field(default_factory=list)
    owner_id: str = ""
    verified: bool = False
    learned_at: str = ""
    verified_at: str = ""

    def usable_by(self, owner_id: str) -> bool:
        """An unverified route may only guide the user who learned it."""
        return self.verified or not self.owner_id or self.owner_id == str(owner_id or "")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class RouteProfileStore:
    def __init__(self, root: str | Path = "data/sitepaths") -> None:
        self.root = Path(root)

    def _file(self, site: str) -> Path:
        safe = "".join(c for c in site.lower() if c.isalnum() or c in "-_")[:40] or "site"
        return self.root / f"{safe}.route.json"

    def get(self, site: str) -> RouteProfile | None:
        try:
            data = json.loads(self._file(site).read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not str(data.get("list_path", "")).startswith("/"):
                return None
            known = {k: data[k] for k in RouteProfile.__dataclass_fields__ if k in data}
            known["site"] = site
            profile = RouteProfile(**known)
            if profile.budget_where not in _BUDGET_WHERE:
                profile.budget_where = "detail"
            return profile
        except (OSError, ValueError, TypeError):
            return None

    def _write(self, profile: RouteProfile) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.root, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(asdict(profile), handle, ensure_ascii=False, indent=1)
            os.replace(tmp, self._file(profile.site))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def save_candidate(self, profile: RouteProfile) -> bool:
        """Remember a freshly learned route. A verified route is never replaced by an unverified one."""
        with _lock:
            current = self.get(profile.site)
            if current is not None and current.verified:
                return False
            profile.learned_at = profile.learned_at or _now()
            profile.verified = False
            self._write(profile)
            return True

    def mark_verified(self, site: str, *, owner_id: str = "") -> bool:
        """The marketplace confirmed a real proposal made through this route."""
        with _lock:
            profile = self.get(site)
            if profile is None or profile.verified:
                return False
            if profile.owner_id and owner_id and profile.owner_id != str(owner_id):
                return False
            profile.verified, profile.verified_at = True, _now()
            self._write(profile)
            return True

    def usable(self, site: str, owner_id: str) -> RouteProfile | None:
        profile = self.get(site)
        return profile if profile is not None and profile.usable_by(owner_id) else None


__all__ = ["RouteProfile", "RouteProfileStore", "sanitize_list_url"]
