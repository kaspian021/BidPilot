from __future__ import annotations

from bidpilot import admin as admin_module
from bidpilot import site_registry as site_registry_module
from bidpilot import settings_store as settings_store_module
from bidpilot.sources.html_market import HtmlMarketSource


def _manual_source(chat_id: str):
    cls = type(
        "ManualMarketForTest",
        (HtmlMarketSource,),
        {
            "_bidpilot_manual_adapter": True,
            "_bidpilot_manual_site_id": "manual-market",
        },
    )
    source = object.__new__(cls)
    source._credential_chat_id = chat_id
    source.name = "manual-market"
    return source


def test_staging_adapter_is_available_only_to_admin(monkeypatch):
    record = {"site_id": "manual-market", "status": "staging"}

    class Registry:
        def get(self, site_id):
            assert site_id == "manual-market"
            return record

    monkeypatch.setattr(site_registry_module, "get_site_registry", lambda: Registry())
    monkeypatch.setattr(settings_store_module, "get_store", lambda: object())
    monkeypatch.setattr(admin_module, "is_admin", lambda chat_id, _store: chat_id == "admin-1")

    allowed, reason = HtmlMarketSource._manual_marketplace_access_allowed(
        _manual_source("admin-1")
    )
    assert allowed is True
    assert reason == ""

    denied, reason = HtmlMarketSource._manual_marketplace_access_allowed(
        _manual_source("regular-user")
    )
    assert denied is False
    assert "محیط تست ادمین" in reason


def test_published_adapter_is_available_to_every_user(monkeypatch):
    class Registry:
        def get(self, site_id):
            return {"site_id": site_id, "status": "published"}

    monkeypatch.setattr(site_registry_module, "get_site_registry", lambda: Registry())
    monkeypatch.setattr(settings_store_module, "get_store", lambda: object())
    monkeypatch.setattr(admin_module, "is_admin", lambda *_args, **_kwargs: False)

    allowed, reason = HtmlMarketSource._manual_marketplace_access_allowed(
        _manual_source("regular-user")
    )
    assert allowed is True
    assert reason == ""


def test_manual_source_fails_closed_when_request_record_disappears(monkeypatch):
    class Registry:
        def get(self, _site_id):
            return None

    monkeypatch.setattr(site_registry_module, "get_site_registry", lambda: Registry())

    allowed, reason = HtmlMarketSource._manual_marketplace_access_allowed(
        _manual_source("admin-1")
    )
    assert allowed is False
    assert "رجیستری" in reason



def test_source_registry_exposes_staging_only_to_admin(monkeypatch):
    from bidpilot.sources import registry as registry_module

    class FakeManualSource:
        _bidpilot_manual_site_id = "manual-market"

    record = {
        "site_id": "manual-market",
        "base_url": "https://manual-market.example",
        "status": "staging",
    }

    class Registry:
        def manual_sites(self, *, include_staging=False):
            return [record] if include_staging else []

    monkeypatch.setattr(registry_module, "_REGISTRY", {"manual-market": FakeManualSource})
    monkeypatch.setattr(registry_module, "_load_builtin", lambda: None)
    monkeypatch.setattr(registry_module, "_manual_record", lambda _site_id: record)
    monkeypatch.setattr(registry_module, "_is_admin", lambda chat_id=None: str(chat_id) == "admin-1")
    def load_manual_adapter(_record):
        FakeManualSource._bidpilot_manual_site_id = "manual-market"
        return FakeManualSource

    monkeypatch.setattr(registry_module, "_load_manual_adapter", load_manual_adapter)
    monkeypatch.setattr(site_registry_module, "get_site_registry", lambda: Registry())

    assert "manual-market" not in registry_module.available_sources(chat_id="regular-user")
    assert "manual-market" in registry_module.available_sources(chat_id="admin-1")

    try:
        registry_module.get_source_class("manual-market", chat_id="regular-user")
    except KeyError:
        pass
    else:
        raise AssertionError("a regular user must not resolve an admin-only staging adapter")

    assert registry_module.get_source_class("manual-market", chat_id="admin-1") is FakeManualSource



def test_admin_can_enter_staging_workspace_without_user_plan_slot(monkeypatch):
    from types import SimpleNamespace

    from bidpilot import admin as admin_module
    from bidpilot import site_registry as site_registry_module
    from bidpilot import sources as sources_module
    from bidpilot import user_sites as user_sites_module

    class StagingSource:
        _bidpilot_manual_site_id = "manual-market"

    selected = []

    monkeypatch.setattr(user_sites_module, "user_sites", lambda *_args: ["parscoders"])
    monkeypatch.setattr(
        user_sites_module,
        "set_user_sites",
        lambda _store, _chat_id, names: selected.extend(names) or list(names),
    )
    monkeypatch.setattr(user_sites_module, "site_ready", lambda *_args: False)
    monkeypatch.setattr(sources_module, "get_source_class", lambda *_args, **_kwargs: StagingSource)
    monkeypatch.setattr(admin_module, "is_admin", lambda *_args, **_kwargs: True)

    class Registry:
        def get(self, site_id):
            assert site_id == "manual-market"
            return {"site_id": site_id, "status": "staging"}

    monkeypatch.setattr(site_registry_module, "get_site_registry", lambda: Registry())

    result = user_sites_module.toggle_user_site(
        object(),
        "admin-1",
        "manual-market",
        SimpleNamespace(max_sites=1),
    )

    assert result.ok is True
    assert result.action == "switched"
    assert result.sites == ["manual-market"]
    assert result.needs_account is True
    assert selected == ["manual-market"]
