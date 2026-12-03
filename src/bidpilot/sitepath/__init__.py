"""Shared, AI-learned site paths (playbooks) for submitting proposals."""

from pathlib import Path as _Path

_managers: dict[str, "object"] = {}


def get_manager(data_dir: str = "data"):
    """One shared manager (and per-site locks) per data directory."""
    from .manager import SitePathManager
    from .store import PlaybookStore

    key = str(data_dir)
    if key not in _managers:
        _managers[key] = SitePathManager(PlaybookStore(_Path(key) / "sitepaths"))
    return _managers[key]
