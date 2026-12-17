"""A requested site goes pending → in integration → testing (admins only) → live (everyone)."""

import pytest

import bidpilot.site_registry as sr
from bidpilot.site_registry import SiteRegistryStore, site_stage, site_visible
from bidpilot.user_sites import registered_sites
from tests.test_site_registry import good_analysis

ADMIN = "7806301378"  # the built-in administrator id
USER = "555"


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("BIDPILOT_SITE_REGISTRY_DIR", str(tmp_path / "registry"))
    sr.reset_site_registry_cache()
    store = SiteRegistryStore()
    yield store
    sr.reset_site_registry_cache()


def _request(registry, url="https://marketsite.ir", requester=USER):
    return registry.create_pending(url, good_analysis(), requested_by=requester)


def test_full_happy_path_and_audit_trail(registry, monkeypatch):
    monkeypatch.setattr(sr, "has_dedicated_route", lambda site_id: True)
    record = _request(registry)
    site = record["site_id"]
    assert record["status"] == "pending_review"

    assert registry.accept_for_integration(site, admin_id=ADMIN)["status"] == "in_integration"
    assert registry.start_testing(site, admin_id=ADMIN)["status"] == "testing"
    live = registry.go_live(site, admin_id=ADMIN, note="۳ پیشنهاد آزمایشی ثبت شد")
    assert live["status"] == "approved" and live["bid_enabled"] is True

    actions = [event["action"] for event in registry.get(site)["history"]]
    assert actions == ["accepted", "testing_started", "went_live"]


def test_testing_needs_a_hand_built_route(registry, monkeypatch):
    monkeypatch.setattr(sr, "has_dedicated_route", lambda site_id: False)
    site = _request(registry)["site_id"]
    registry.accept_for_integration(site, admin_id=ADMIN)
    with pytest.raises(ValueError, match="مسیر اختصاصی"):
        registry.start_testing(site, admin_id=ADMIN)
    assert registry.get(site)["status"] == "in_integration"


def test_steps_cannot_be_skipped(registry, monkeypatch):
    monkeypatch.setattr(sr, "has_dedicated_route", lambda site_id: True)
    site = _request(registry)["site_id"]
    with pytest.raises(ValueError):
        registry.start_testing(site, admin_id=ADMIN)  # not accepted yet
    with pytest.raises(ValueError):
        registry.go_live(site, admin_id=ADMIN)  # never tested
    registry.accept_for_integration(site, admin_id=ADMIN)
    with pytest.raises(ValueError):
        registry.accept_for_integration(site, admin_id=ADMIN)  # twice


def test_emergency_brake_returns_a_live_site_to_admin_only_testing(registry, monkeypatch):
    monkeypatch.setattr(sr, "has_dedicated_route", lambda site_id: True)
    site = _request(registry)["site_id"]
    registry.accept_for_integration(site, admin_id=ADMIN)
    registry.start_testing(site, admin_id=ADMIN)
    registry.go_live(site, admin_id=ADMIN)
    back = registry.back_to_testing(site, admin_id=ADMIN, note="فرم عوض شده")
    assert back["status"] == "testing" and back["bid_enabled"] is False
    assert site_visible(site, admin=False) is False and site_visible(site, admin=True) is True


def test_a_live_site_cannot_be_rejected_directly(registry, monkeypatch):
    monkeypatch.setattr(sr, "has_dedicated_route", lambda site_id: True)
    site = _request(registry)["site_id"]
    registry.accept_for_integration(site, admin_id=ADMIN)
    registry.start_testing(site, admin_id=ADMIN)
    registry.go_live(site, admin_id=ADMIN)
    with pytest.raises(ValueError):
        registry.reject_request(site, admin_id=ADMIN)


def test_rejection_keeps_the_reason_for_the_requester(registry):
    site = _request(registry)["site_id"]
    rejected = registry.reject_request(site, admin_id=ADMIN, reason="  <b>پرداخت امن ندارد</b> ")
    assert rejected["status"] == "rejected"
    assert "<" not in rejected["review_reason"] and "پرداخت امن ندارد" in rejected["review_reason"]
    assert [r["site_id"] for r in registry.requested_by(USER)] == [site]
    assert registry.requested_by("other") == []


# ----------------------------------------------------------------------------- visibility
def test_stage_visibility_rules(registry, monkeypatch):
    monkeypatch.setattr(sr, "has_dedicated_route", lambda site_id: True)
    assert site_stage("ponisha") == "approved"  # built-in sites have no record: live
    site = _request(registry)["site_id"]
    for stage_action in (None, "accept", "test"):
        if stage_action == "accept":
            registry.accept_for_integration(site, admin_id=ADMIN)
        if stage_action == "test":
            registry.start_testing(site, admin_id=ADMIN)
        stage = site_stage(site)
        assert site_visible(site, admin=False) is False
        assert site_visible(site, admin=True) is (stage == "testing")
    registry.go_live(site, admin_id=ADMIN)
    assert site_visible(site, admin=False) and site_visible(site, admin=True)


def test_users_never_see_a_site_that_is_not_live(registry, monkeypatch):
    monkeypatch.setattr(sr, "has_dedicated_route", lambda site_id: True)
    # a developer-built package exists under the requested site's id
    monkeypatch.setattr("bidpilot.sources.available_sources", lambda: ["mock", "ponisha", "marketsite-ir"])
    site = _request(registry)["site_id"]
    assert site == "marketsite-ir"
    assert "marketsite-ir" not in registered_sites(chat_id=USER)
    assert "marketsite-ir" not in registered_sites(chat_id=ADMIN)  # still only a request

    registry.accept_for_integration(site, admin_id=ADMIN)
    registry.start_testing(site, admin_id=ADMIN)
    assert "marketsite-ir" not in registered_sites(chat_id=USER)
    assert "marketsite-ir" in registered_sites(chat_id=ADMIN)  # testing: administrators only

    registry.go_live(site, admin_id=ADMIN)
    assert "marketsite-ir" in registered_sites(chat_id=USER)
