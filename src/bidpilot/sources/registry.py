"""Registry for built-in and administrator-authored marketplace adapters.

Custom adapters are checked-in Python packages, never generated from user input or
LLM output. A staged package is visible only to administrators; published packages
are visible to every user.
"""
from __future__ import annotations

import importlib
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..config import AppConfig, Secrets
from .base import Source

log = logging.getLogger(__name__)

_REGISTRY: dict[str, type[Source]] = {}
_BUILTINS_LOADED = False
_SITE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")


def _requester(chat_id: str | int | None = None) -> str | None:
    if chat_id is not None:
        return str(chat_id)
    try:
        from ..per_user import current_chat_id

        value = current_chat_id.get()
        return str(value) if value is not None else None
    except Exception:
        return None


def _is_admin(chat_id: str | int | None = None) -> bool:
    cid = _requester(chat_id)
    if not cid:
        return False
    try:
        from ..admin import is_admin
        from ..settings_store import get_store

        return is_admin(cid, get_store())
    except Exception:
        return False


def register_source(name: str) -> Callable[[type[Source]], type[Source]]:
    def decorator(cls: type[Source]) -> type[Source]:
        key = str(name).strip().lower()
        if not _SITE_ID.fullmatch(key):
            raise ValueError(f"invalid marketplace adapter id: {name!r}")
        existing = _REGISTRY.get(key)
        if existing is not None and existing is not cls:
            raise ValueError(f"marketplace adapter {key!r} is already registered")
        cls.name = key
        _REGISTRY[key] = cls
        return cls

    return decorator


def _load_builtin() -> None:
    global _BUILTINS_LOADED
    if _BUILTINS_LOADED:
        return
    _BUILTINS_LOADED = True
    from . import karlancer, mock, parscoders, ponisha  # noqa: F401


def _manual_record(site_id: str) -> dict[str, Any] | None:
    try:
        from ..site_registry import get_site_registry

        return get_site_registry().get(site_id)
    except Exception:
        log.exception("[SITE_REGISTRY] could not read site record site_id=%s", site_id)
        return None


def _load_manual_adapter(record: dict[str, Any]) -> type[Source] | None:
    """Import only an adapter package committed by the product maintainers."""
    site_id = str(record.get("site_id") or "").strip().lower()
    if not _SITE_ID.fullmatch(site_id):
        return None
    package_root = Path(__file__).resolve().parent
    package_dir = (package_root / site_id).resolve()
    if package_dir.parent != package_root:
        return None
    required = (package_dir / "__init__.py", package_dir / "adapter.py", package_dir / "config.yaml")
    if not all(item.is_file() for item in required):
        log.warning("[SITE_REGISTRY] manual adapter package incomplete site_id=%s", site_id)
        return None

    try:
        importlib.import_module(f".{site_id}.adapter", package=__package__)
    except Exception:
        log.exception("[SITE_REGISTRY] manual adapter import failed site_id=%s", site_id)
        return None

    cls = _REGISTRY.get(site_id)
    from .html_market import HtmlMarketSource

    if cls is None or not isinstance(cls, type) or not issubclass(cls, HtmlMarketSource):
        log.error("[SITE_REGISTRY] manual adapter must subclass HtmlMarketSource site_id=%s", site_id)
        return None
    if not getattr(cls, "_bidpilot_manual_adapter", False):
        log.error("[SITE_REGISTRY] adapter missing manual-adapter declaration site_id=%s", site_id)
        return None
    expected = str(record.get("base_url") or "").rstrip("/")
    actual = str(getattr(cls, "default_base_url", "") or "").rstrip("/")
    if not expected or actual != expected:
        log.error("[SITE_REGISTRY] adapter origin mismatch site_id=%s", site_id)
        return None
    config_path = Path(getattr(cls, "config_file", package_dir / "config.yaml")).resolve()
    if config_path != (package_dir / "config.yaml").resolve():
        log.error("[SITE_REGISTRY] adapter config must live inside its package site_id=%s", site_id)
        return None
    settings = getattr(cls, "default_settings", None)
    if not isinstance(settings, dict):
        log.error("[SITE_REGISTRY] adapter settings missing site_id=%s", site_id)
        return None
    configured_origin = str(settings.get("base_url") or actual).rstrip("/")
    if configured_origin != expected:
        log.error("[SITE_REGISTRY] configured origin mismatch site_id=%s", site_id)
        return None
    discovery = settings.get("discovery") or {}
    if str(discovery.get("mode") or "").strip().lower() not in {"selectors", "off"}:
        log.error("[SITE_REGISTRY] manual adapter must use deterministic discovery site_id=%s", site_id)
        return None
    bid = settings.get("bid") or {}
    if bid.get("enabled") is not True:
        log.error("[SITE_REGISTRY] manual adapter has no explicit bid-enabled config site_id=%s", site_id)
        return None
    if str(bid.get("playbook") or "").strip().lower() not in {"off", "false", "no", "0"}:
        log.error("[SITE_REGISTRY] manual adapter must use its hand-written submission flow site_id=%s", site_id)
        return None
    if getattr(cls, "_bidpilot_manual_adapter", False) is not True:
        log.error("[SITE_REGISTRY] adapter missing manual-adapter declaration site_id=%s", site_id)
        return None
    cls._bidpilot_manual_site_id = site_id
    return cls


def validate_manual_adapter_package(site_id: str, expected_base_url: str) -> type[Source]:
    """Load a hand-written package during staging and verify its registered origin."""
    record = _manual_record(str(site_id))
    if not record or record.get("status") not in {"in_development", "staging"}:
        raise ValueError("درخواست سایت باید ابتدا به مرحلهٔ توسعه رسیده باشد.")
    if str(record.get("base_url") or "").rstrip("/") != str(expected_base_url or "").rstrip("/"):
        raise ValueError("دامنهٔ مورد انتظار با درخواست ثبت‌شده مطابقت ندارد.")
    cls = _load_manual_adapter(record)
    if cls is None:
        raise ValueError(
            "بستهٔ آداپتر دستی معتبر نیست. وجود adapter.py، config.yaml، ثبت Source و تنظیمات ارسال لازم است."
        )
    return cls


def available_sources(chat_id: str | int | None = None) -> list[str]:
    """Built-ins + published adapters; staging adapters only for administrators."""
    _load_builtin()
    include_staging = _is_admin(chat_id)
    valid_manual_ids: set[str] = set()
    try:
        from ..site_registry import get_site_registry

        for record in get_site_registry().manual_sites(include_staging=include_staging):
            status = str(record.get("status") or "")
            if status == "staging" and not include_staging:
                continue
            if status not in {"published", "staging"}:
                continue
            if _load_manual_adapter(record) is not None:
                valid_manual_ids.add(str(record.get("site_id") or ""))
    except Exception:
        log.exception("[SITE_REGISTRY] manual adapter registry refresh failed")
    names = set(_REGISTRY)
    for name in list(names):
        cls = _REGISTRY[name]
        site_id = str(getattr(cls, "_bidpilot_manual_site_id", "") or "")
        if not site_id:
            continue
        record = _manual_record(site_id)
        status = str((record or {}).get("status") or "")
        visible = status == "published" or (status == "staging" and include_staging)
        if not visible or site_id not in valid_manual_ids:
            names.discard(name)
    return sorted(names)


def get_source_class(name: str, chat_id: str | int | None = None) -> type[Source]:
    key = str(name).strip().lower()
    visible = set(available_sources(chat_id=chat_id))
    if key not in visible:
        raise KeyError(f"Unknown or unavailable source {key!r}. Available: {', '.join(sorted(visible))}")
    cls = _REGISTRY[key]
    site_id = str(getattr(cls, "_bidpilot_manual_site_id", "") or "")
    if site_id:
        record = _manual_record(site_id)
        status = str((record or {}).get("status") or "")
        if status != "published" and not (status == "staging" and _is_admin(chat_id)):
            raise KeyError(f"Marketplace {key!r} is not available to this account")
    return cls


def create_source(
    name: str,
    settings: dict[str, Any],
    config: AppConfig,
    secrets: Secrets,
    client: Any | None = None,
    *,
    chat_id: str | int | None = None,
) -> Source:
    source = get_source_class(name, chat_id=chat_id)(
        settings=settings, config=config, secrets=secrets, client=client
    )
    requester = _requester(chat_id)
    try:
        source._bidpilot_chat_id = requester
    except Exception:
        pass
    return source


__all__ = ["register_source", "available_sources", "get_source_class", "create_source", "validate_manual_adapter_package"]
