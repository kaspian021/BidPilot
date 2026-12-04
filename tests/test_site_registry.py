import pytest

from bidpilot.config import AppConfig, get_secrets
from bidpilot.site_registry import (
    SiteAnalysis,
    SiteRegistryStore,
    reset_site_registry_cache,
    validate_site_url,
)
from bidpilot.sources import available_sources, create_source, get_source_class


def good_analysis(**overrides):
    data = {
        "is_freelance_marketplace": True,
        "site_name": "بازار نمونه",
        "confidence": 0.96,
        "summary": "فهرست پروژه و صفحه جزئیات فریلنسر دارد.",
        "evidence": ["فهرست پروژه‌های باز", "صفحه جزئیات پروژه با بودجه و توضیح"],
        "login_path": "/login",
        "listing_path": "/projects",
        "card_selector": "article.project-card",
        "title_selector": "h2 a",
        "project_link_selector": "h2 a",
        "budget_selector": ".budget",
        "detail_path_template": "/projects/{external_id}",
    }
    data.update(overrides)
    return SiteAnalysis.model_validate(data)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org",
        "https://localhost",
        "https://service.internal",
        "https://127.0.0.1",
        "https://10.0.0.8",
        "https://example.org/admin",
        "https://user:pass@example.org",
        "https://example.org/?next=/",
    ],
)
def test_site_url_rejects_non_public_or_non_origin_urls(url):
    with pytest.raises(ValueError):
        validate_site_url(url)


def test_site_url_normalizes_public_https_domain():
    assert validate_site_url("https://Example.ORG/") == "https://example.org"


@pytest.mark.parametrize(
    "override",
    [
        {"listing_path": "https://evil.example/projects"},
        {"login_path": "//evil.example/login"},
        {"detail_path_template": "/project/{external_id}/../login"},
        {"card_selector": "javascript:alert(1)"},
        {"project_link_selector": "a{background:url(x)}"},
        {"site_name": "x"},
    ],
)
def test_site_analysis_rejects_unsafe_or_incomplete_site_profiles(override):
    with pytest.raises(ValueError):
        good_analysis(**override)


def test_market_config_is_declarative_and_contains_no_credentials():
    analysis = good_analysis()
    config = analysis.market_config("https://marketplace.example.org")
    assert config["base_url"] == "https://marketplace.example.org"
    assert config["auth"]["login_url"] == "/login"
    assert config["list"]["path"] == "/projects"
    assert config["detail"]["path"] == "/projects/{external_id}"
    assert config["bid"]["browser_submit"] is True
    assert "password" not in str(config).lower()
    assert "cookie=" not in str(config).lower()


def test_custom_site_is_invisible_until_admin_approval(tmp_path):
    registry = SiteRegistryStore(tmp_path)
    pending = registry.create_pending(
        "https://marketplace.example.org",
        good_analysis(),
        requested_by="telegram-user-42",
    )
    assert pending["status"] == "pending_review"
    assert registry.approved() == []
    assert registry.get(pending["site_id"])["requested_by"] == "telegram-user-42"

    with pytest.raises(ValueError):
        registry.create_pending(
            "https://marketplace.example.org",
            good_analysis(),
            requested_by="telegram-user-43",
        )

    approved = registry.approve(pending["site_id"], admin_id="admin-1")
    assert approved["status"] == "approved"
    assert approved["approved_by"] == "admin-1"
    assert [x["site_id"] for x in registry.approved()] == [pending["site_id"]]


def test_rejected_site_never_enters_approved_registry(tmp_path):
    registry = SiteRegistryStore(tmp_path)
    pending = registry.create_pending(
        "https://another-market.example.org",
        good_analysis(),
        requested_by="123",
    )
    rejected = registry.reject(pending["site_id"], admin_id="admin-1", reason="not relevant")
    assert rejected["status"] == "rejected"
    assert registry.approved() == []
    with pytest.raises(ValueError):
        registry.approve(pending["site_id"], admin_id="admin-1")


def test_approved_site_is_loaded_as_a_dynamic_market_adapter(tmp_path, monkeypatch):
    monkeypatch.setenv("BIDPILOT_SITE_REGISTRY_DIR", str(tmp_path / "site-registry"))
    reset_site_registry_cache()
    registry = SiteRegistryStore()
    record = registry.create_pending(
        "https://new-freelance-market.example.org",
        good_analysis(),
        requested_by="123",
    )
    assert record["site_id"] not in available_sources()
    registry.approve(record["site_id"], admin_id="owner")

    assert record["site_id"] in available_sources()
    cls = get_source_class(record["site_id"])
    assert cls.default_base_url == "https://new-freelance-market.example.org"
    source = create_source(record["site_id"], {}, AppConfig(), get_secrets())
    assert source.base_url == "https://new-freelance-market.example.org"
    assert source.settings["list"]["path"] == "/projects"
    reset_site_registry_cache()
