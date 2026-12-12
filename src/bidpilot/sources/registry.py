"""Source registry — the extension point for new marketplaces."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..config import AppConfig, Secrets
from .base import Source

_REGISTRY: dict[str, type[Source]] = {}
_BUILTINS_LOADED = False


def register_source(name: str) -> Callable[[type[Source]], type[Source]]:
    def decorator(cls: type[Source]) -> type[Source]:
        cls.name = name
        _REGISTRY[name] = cls
        return cls

    return decorator


def available_sources() -> list[str]:
    _load_builtin()
    _load_custom()
    return sorted(_REGISTRY)


def get_source_class(name: str) -> type[Source]:
    _load_builtin()
    _load_custom()
    try:
        return _REGISTRY[name]
    except KeyError as exc:
        raise KeyError(f"Unknown source {name!r}. Available: {', '.join(sorted(_REGISTRY))}") from exc


def create_source(
    name: str,
    settings: dict[str, Any],
    config: AppConfig,
    secrets: Secrets,
    client: Any | None = None,
) -> Source:
    return get_source_class(name)(settings=settings, config=config, secrets=secrets, client=client)


def _load_builtin() -> None:
    """Import built-in adapters once so their decorators run."""
    global _BUILTINS_LOADED
    if _BUILTINS_LOADED:
        return
    _BUILTINS_LOADED = True
    # A site package added by a developer (sources/<name>/ with its adapter) is picked up
    # without touching this file; a broken package must never take the other sites down.
    import importlib
    import logging
    import pkgutil
    from pathlib import Path

    from . import karlancer, mock, parscoders, ponisha  # noqa: F401

    for module in pkgutil.iter_modules([str(Path(__file__).parent)]):
        if module.ispkg and not module.name.startswith("_"):
            try:
                importlib.import_module(f"{__package__}.{module.name}")
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).warning(
                    "[SITE_PACK] could not load sources/%s", module.name, exc_info=True
                )


def _load_custom() -> None:
    """Register only administrator-approved declarative marketplace profiles."""
    _load_builtin()
    try:
        from ..site_registry import get_site_registry
        from .html_market import HtmlMarketSource

        for record in get_site_registry().approved():
            name = str(record.get("site_id") or "").strip().lower()
            if not name:
                continue
            base_url = str(record.get("base_url") or "").rstrip("/")
            settings = record.get("config")
            if not isinstance(settings, dict) or not base_url:
                continue

            existing = _REGISTRY.get(name)
            if existing is not None:
                # Admin approval may change a custom site's live-bid gate while
                # the process is running. Refresh its class defaults in-place;
                # never overwrite a built-in adapter that happens to share a key.
                if getattr(existing, "_bidpilot_custom_marketplace", False):
                    existing.default_base_url = base_url
                    existing.default_settings = settings
                continue

            # Site profiles are data, not generated Python modules.
            cls = type(
                f"CustomMarketplace_{name.replace('-', '_')}",
                (HtmlMarketSource,),
                {
                    "name": name,
                    "_bidpilot_custom_marketplace": True,
                    "default_base_url": base_url,
                    "default_settings": settings,
                    "config_file": __import__("pathlib").Path("data/site_registry") / f"{name}.yaml",
                },
            )
            _REGISTRY[name] = cls
    except Exception:
        # A corrupt/unavailable custom registry must never prevent built-in sites from loading.
        return


__all__ = [
    "register_source",
    "available_sources",
    "get_source_class",
    "create_source",
]
