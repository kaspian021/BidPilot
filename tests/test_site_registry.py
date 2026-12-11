import json
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from bidpilot.config import AppConfig, get_secrets
from bidpilot.site_registry import (
    SiteAnalysis,
    SiteRegistryStore,
    SiteScreening,
    _analyze_login_profile,
    _fetch_public_html,
    _validate_bid_form,
    derive_public_trust_report,
    reset_site_registry_cache,
    select_site_discovery_paths,
    validate_site_url,
)
from bidpilot.sources import available_sources, create_source, get_source_class
from bidpilot.sources.html_market import HtmlMarketSource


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
        "bid_form_selector": "form#bid",
        "amount_selector": "input[name='amount']",
        "proposal_selector": "textarea[name='proposal']",
        "submit_selector": "button[type='submit']",
        "success_markers": ["پیشنهاد شما با موفقیت ثبت شد"],
    }
    data.update(overrides)
    return SiteAnalysis.model_validate(data)


def test_custom_site_evidence_budget_reserves_space_for_trust_and_login_pages():
    links = [(f"/projects/{i}", f"Project {i}") for i in range(10)] + [
        ("/login", "ورود"),
        ("/about-us", "About us"),
        ("/contact", "تماس با ما"),
        ("/terms", "Terms and Conditions"),
        ("/privacy", "Privacy Policy"),
        ("/payments", "Payment and Refund"),
        ("/complaints", "Dispute and Complaint"),
    ]
    selected = select_site_discovery_paths(links, limit=8)

    assert len(selected) == 8
    assert len([path for path in selected if path.startswith("/projects/")]) == 2
    assert "/login" in selected
    assert (
        sum(
            path in selected
            for path in ("/about-us", "/contact", "/terms", "/privacy", "/payments", "/complaints")
        )
        == 5
    )


def test_public_trust_screening_reports_only_fetched_transparency_pages():
    signals, risks = derive_public_trust_report(
        [
            {"url": "https://market.example/about-us", "title": "درباره ما"},
            {"url": "https://market.example/contact", "title": "تماس با ما"},
            {"url": "https://market.example/legal/privacy-policy", "title": "Privacy Policy"},
            {"url": "https://market.example/projects", "title": "پروژه‌ها"},
        ]
    )
    assert "شناسه و معرفی مجموعه" in signals
    assert "راه ارتباط با سایت" in signals
    assert "سیاست حریم خصوصی" in signals
    assert not any("حریم خصوصی" in risk for risk in risks)
    assert any("شرایط و قوانین" in risk for risk in risks)
    assert any("سیاست پرداخت" in risk for risk in risks)

    # No page evidence means no positive trust signal; missing information is explicit.
    empty_signals, empty_risks = derive_public_trust_report([])
    assert empty_signals == []
    assert len(empty_risks) == 6


@pytest.mark.asyncio
async def test_custom_site_registration_defers_login_route_to_runtime_detector():
    class LLM:
        def __init__(self):
            self.calls = 0

        async def complete(self, *_args, **_kwargs):
            self.calls += 1
            raise AssertionError("custom-site login discovery must not call the LLM at registration")

    llm = LLM()
    profile = await _analyze_login_profile(
        "<html><body><form><input type='password'></form></body></html>",
        "https://freelance.example/login",
        llm,
        site="pending",
    )

    assert profile is None
    assert llm.calls == 0


@pytest.mark.asyncio
async def test_custom_site_registration_rejects_external_or_get_login_forms():
    external_html = """
    <form id="login" method="post" action="https://identity.example/collect">
      <input id="email" name="email"><button id="submit" type="submit">ورود</button>
    </form>
    """
    get_html = """
    <form id="login" method="get" action="/login">
      <input id="email" name="email"><button id="submit" type="submit">ورود</button>
    </form>
    """
    answer = {
        "login_path": "/login",
        "phases": [
            {
                "inputs": [{"kind": "identifier", "label": "ایمیل", "selector": "#email"}],
                "submit_selector": "#submit",
            }
        ],
    }

    class LLM:
        async def complete(self, system, user, **kwargs):
            class Response:
                text = json.dumps(answer, ensure_ascii=False)

            return Response()

    llm = LLM()
    assert (
        await _analyze_login_profile(external_html, "https://freelance.example/login", llm, site="pending")
        is None
    )
    assert (
        await _analyze_login_profile(get_html, "https://freelance.example/login", llm, site="pending") is None
    )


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
    assert config["auth"]["require_auth_markers"] is True
    assert config["bid"]["enabled"] is False
    assert config["bid"]["browser_submit"] is False
    assert config["bid"]["form_selectors"] == []
    assert config["bid"]["fields"]["amount"] == []

    verified = good_analysis(bid_ready=True, bid_validation_note="فرم بررسی شد.")
    verified_config = verified.market_config("https://marketplace.example.org", bid_enabled=True)
    assert verified_config["bid"]["enabled"] is True
    assert verified_config["bid"]["browser_submit"] is True
    # Form verification alone is not permission to submit live bids.
    assert verified.market_config("https://marketplace.example.org")["bid"]["enabled"] is False
    assert verified_config["bid"]["form_selectors"] == ["form#bid"]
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


def test_pending_custom_site_does_not_persist_a_login_playbook(tmp_path):
    registry = SiteRegistryStore(tmp_path)
    record = registry.create_pending(
        "https://marketplace-with-login-profile.example.org",
        good_analysis(),
        requested_by="123",
    )
    saved = SiteAnalysis.model_validate(record["analysis"])
    # The login form is rendered and detected independently for each user's
    # browser session. Shared site records contain no CSS selectors or phases.
    assert saved.login_profile is None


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


def _screening_report() -> SiteScreening:
    return SiteScreening(
        is_freelance_marketplace=True,
        confidence=0.96,
        summary="کارفرما پروژه منتشر می‌کند و فریلنسر می‌تواند پیشنهاد ارسال کند.",
        evidence=[
            "فهرست پروژه‌های باز برای فریلنسرها",
            "فرم ارسال پیشنهاد برای پروژه",
        ],
        trust_assessment="صفحات عمومی برای غربالگری اولیه بررسی شدند؛ اعتبار حقوقی و پرداخت نیازمند بررسی مدیر است.",
    )


def test_new_site_request_stores_screening_only_and_never_auto_publishes(tmp_path):
    registry = SiteRegistryStore(tmp_path)
    record = registry.create_request(
        name="بازار نمونه",
        base_url="https://new-freelance-market.example.org",
        screening=_screening_report(),
        requested_by="telegram-user-42",
    )

    assert record["status"] == "pending_admin"
    assert record["requested_by"] == "telegram-user-42"
    assert "screening" in record
    assert "config" not in record
    assert "analysis" not in record
    assert registry.manual_sites() == []
    assert registry.manual_sites(include_staging=True) == []
    assert registry.user_requests("telegram-user-42")[0]["site_id"] == record["site_id"]

    with pytest.raises(ValueError, match="قبلاً ثبت"):
        registry.create_request(
            name="نام دوم",
            base_url="https://new-freelance-market.example.org",
            screening=_screening_report(),
            requested_by="another-user",
        )


def test_site_request_must_pass_screening_before_entering_admin_queue(tmp_path):
    registry = SiteRegistryStore(tmp_path)
    bad = SiteScreening(
        is_freelance_marketplace=False,
        confidence=0.99,
        summary="این وب‌سایت فروشگاه اینترنتی است.",
        evidence=["فروش محصولات"],
    )
    with pytest.raises(ValueError, match="شواهد کافی"):
        registry.create_request(
            name="فروشگاه",
            base_url="https://shop.example.org",
            screening=bad,
            requested_by="123",
        )
    assert registry.list() == []


def test_manual_adapter_lifecycle_requires_admin_staging_test_before_publish(tmp_path):
    registry = SiteRegistryStore(tmp_path)
    request = registry.create_request(
        name="بازار نمونه",
        base_url="https://manual-market.example.org",
        screening=_screening_report(),
        requested_by="123",
    )
    site_id = request["site_id"]

    with pytest.raises(ValueError, match="توسعه"):
        registry.mark_staging(site_id, admin_id="admin-1", adapter_version="abc123")

    development = registry.accept_for_development(site_id, admin_id="admin-1")
    assert development["status"] == "in_development"
    with pytest.raises(ValueError, match="ارسال واقعی"):
        registry.publish(site_id, admin_id="admin-1")

    staging = registry.mark_staging(site_id, admin_id="admin-1", adapter_version="abc123")
    assert staging["status"] == "staging"
    assert registry.manual_sites() == []
    assert registry.manual_sites(include_staging=True)[0]["site_id"] == site_id

    # A preview/dry-run cannot satisfy this transition; the registry only accepts
    # a server-side attestation written after a confirmed SUBMITTED result.
    passed = registry.record_test_success(site_id, admin_id="admin-1", project_id="765432")
    assert passed["test_status"] == "passed"
    assert passed["test_by"] == "admin-1"
    assert passed["test_project_id"] == "765432"

    published = registry.publish(site_id, admin_id="admin-1")
    assert published["status"] == "published"
    assert published["published_by"] == "admin-1"
    assert registry.manual_sites()[0]["site_id"] == site_id
    assert registry.manual_sites(include_staging=True)[0]["status"] == "published"


def test_rejected_new_request_never_becomes_a_manual_marketplace(tmp_path):
    registry = SiteRegistryStore(tmp_path)
    request = registry.create_request(
        name="بازار نامعتبر",
        base_url="https://rejected-market.example.org",
        screening=_screening_report(),
        requested_by="123",
    )
    rejected = registry.reject_request(
        request["site_id"], admin_id="admin-1", reason="شفافیت کافی ندارد"
    )
    assert rejected["status"] == "rejected"
    assert registry.manual_sites(include_staging=True) == []



def test_bid_form_validation_requires_live_controls_and_site_success_marker():
    analysis = good_analysis()
    html = """
    <form id="bid" action="/projects/123/propose" method="post">
      <input name="amount" type="number">
      <textarea name="proposal"></textarea>
      <button type="submit">ارسال پیشنهاد</button>
    </form>
    """
    ready, note = _validate_bid_form(
        html,
        analysis,
        base_url="https://marketplace.example.org",
        detail_url="https://marketplace.example.org/projects/123",
    )
    assert ready is True
    assert "بررسی شدند" in note

    # A form without the configured proposal/amount/submit controls must be read-only.
    incomplete = '<form id="bid"><textarea name="proposal"></textarea></form>'
    ready, _ = _validate_bid_form(
        incomplete,
        analysis,
        base_url="https://marketplace.example.org",
        detail_url="https://marketplace.example.org/projects/123",
    )
    assert ready is False

    # Even a structurally correct form is not live-enabled without a site-specific
    # success signal; a generic HTTP 200 is not proof that the bid was accepted.
    no_success = good_analysis(success_markers=[])
    ready, _ = _validate_bid_form(
        html,
        no_success,
        base_url="https://marketplace.example.org",
        detail_url="https://marketplace.example.org/projects/123",
    )
    assert ready is False


def test_bid_form_validation_rejects_cross_origin_submission():
    analysis = good_analysis()
    html = """
    <form id="bid" action="https://collector.invalid/submit" method="post">
      <input name="amount" type="number">
      <textarea name="proposal"></textarea>
      <button type="submit">ارسال پیشنهاد</button>
    </form>
    """
    ready, note = _validate_bid_form(
        html,
        analysis,
        base_url="https://marketplace.example.org",
        detail_url="https://marketplace.example.org/projects/123",
    )
    assert ready is False
    assert "دامنه‌ای خارج" in note


@pytest.mark.asyncio
async def test_site_discovery_pins_validated_ip_and_preserves_tls_hostname(monkeypatch):
    from bidpilot import site_registry

    resolver = AsyncMock(side_effect=[{"93.184.216.34"}, {"93.184.216.34"}])
    monkeypatch.setattr(site_registry, "_resolve_public_host", resolver)

    with respx.mock() as router:
        route = router.get("https://93.184.216.34/projects").mock(
            return_value=httpx.Response(
                200,
                text="<html><body>public project listing</body></html>",
                headers={"content-type": "text/html; charset=utf-8"},
            )
        )
        async with httpx.AsyncClient(trust_env=False) as client:
            html = await _fetch_public_html(
                client,
                "https://marketplace.example.org/projects",
                "https://marketplace.example.org",
            )

    assert "public project listing" in html
    request = route.calls.last.request
    assert request.url.host == "93.184.216.34"
    assert request.headers["host"] == "marketplace.example.org"
    assert request.extensions["sni_hostname"] == "marketplace.example.org"
    assert resolver.await_count == 2


def test_live_bidding_requires_publication_and_a_second_admin_approval(tmp_path):
    registry = SiteRegistryStore(tmp_path)
    pending = registry.create_pending(
        "https://verified-market.example.org",
        good_analysis(bid_ready=True, bid_validation_note="فرم واقعی بررسی شد."),
        requested_by="123",
    )
    assert pending["config"]["bid"]["enabled"] is False
    assert pending["bid_ready"] is True
    with pytest.raises(ValueError):
        registry.enable_bidding(pending["site_id"], admin_id="admin-1")

    approved = registry.approve(pending["site_id"], admin_id="admin-1")
    assert approved["status"] == "approved"
    assert approved["config"]["bid"]["enabled"] is False
    assert approved["bid_enabled"] is False

    # The person who published a site cannot also grant its live-bid permission.
    with pytest.raises(ValueError, match="مدیر دوم"):
        registry.enable_bidding(pending["site_id"], admin_id="admin-1")

    enabled = registry.enable_bidding(pending["site_id"], admin_id="admin-2")
    assert enabled["bid_enabled"] is True
    assert enabled["bid_enabled_by"] == "admin-2"
    assert enabled["config"]["bid"]["enabled"] is True
    assert registry.approved()[0]["config"]["bid"]["enabled"] is True

    disabled = registry.disable_bidding(pending["site_id"], admin_id="admin-3")
    assert disabled["bid_enabled"] is False
    assert disabled["bid_disabled_by"] == "admin-3"
    assert disabled["config"]["bid"]["enabled"] is False
    assert registry.approved()[0]["config"]["bid"]["browser_submit"] is False


def test_unverified_marketplace_cannot_enable_live_bidding(tmp_path):
    registry = SiteRegistryStore(tmp_path)
    pending = registry.create_pending(
        "https://read-only-market.example.org",
        good_analysis(),
        requested_by="123",
    )
    registry.approve(pending["site_id"], admin_id="admin-1")
    with pytest.raises(ValueError, match="آماده نیست"):
        registry.enable_bidding(pending["site_id"], admin_id="admin-1")


@pytest.mark.asyncio
async def test_html_market_source_never_submits_when_bidding_is_disabled():
    source = object.__new__(HtmlMarketSource)
    source.settings = {
        "bid": {
            "enabled": False,
            "disabled_reason": "فرم ارسال هنوز بررسی نشده است.",
        }
    }
    sentinel = object()
    source.fail = lambda _message: sentinel

    result = await HtmlMarketSource.submit_bid(source, None, None, 100, 3)
    assert result is sentinel


def test_legacy_approved_site_is_migrated_to_read_only(tmp_path):
    registry = SiteRegistryStore(tmp_path)
    pending = registry.create_pending(
        "https://legacy-market.example.org",
        good_analysis(),
        requested_by="123",
    )
    registry.approve(pending["site_id"], admin_id="admin-1")

    path = tmp_path / "sites.json"
    records = json.loads(path.read_text(encoding="utf-8"))
    legacy = records[0]
    legacy["analysis"].pop("bid_ready", None)
    legacy["analysis"].pop("bid_validation_note", None)
    legacy.pop("bid_ready", None)
    legacy.pop("bid_enabled", None)
    legacy["config"]["bid"]["browser_submit"] = True
    legacy["config"]["bid"].pop("enabled", None)
    path.write_text(json.dumps(records), encoding="utf-8")

    migrated = registry.approved()[0]
    assert migrated["bid_enabled"] is False
    assert migrated["config"]["bid"]["enabled"] is False
    assert migrated["config"]["bid"]["browser_submit"] is False


@pytest.mark.asyncio
async def test_custom_marketplace_user_override_cannot_unlock_live_bidding():
    custom_cls = type(
        "ReadOnlyCustomMarket",
        (HtmlMarketSource,),
        {
            "_bidpilot_custom_marketplace": True,
            "default_settings": {
                "bid": {
                    "enabled": False,
                    "disabled_reason": "فعال‌سازی مدیر انجام نشده است.",
                    "browser_submit": False,
                    "form_selectors": [],
                    "fields": {},
                    "success_text_contains": [],
                }
            },
        },
    )
    source = object.__new__(custom_cls)
    source.settings = {"bid": {"enabled": True}}
    sentinel = object()
    source.fail = lambda _message: sentinel

    result = await HtmlMarketSource.submit_bid(source, None, None, 100, 3)
    assert result is sentinel


def test_registry_corruption_fails_closed_without_overwriting_existing_file(tmp_path):
    registry = SiteRegistryStore(tmp_path)
    path = tmp_path / "sites.json"
    path.write_text("{corrupt", encoding="utf-8")

    with pytest.raises(RuntimeError, match="رجیستری"):
        registry.create_pending(
            "https://safe-market.example.org",
            good_analysis(),
            requested_by="123",
        )

    assert path.read_text(encoding="utf-8") == "{corrupt"


def test_bid_form_validation_rejects_contenteditable_as_native_form_field():
    analysis = good_analysis(proposal_selector="#proposal")
    html = """
    <form id="bid" action="/projects/123/propose" method="post">
      <input name="amount" type="number">
      <div id="proposal" contenteditable="true"></div>
      <button type="submit">ارسال پیشنهاد</button>
    </form>
    """
    ready, _ = _validate_bid_form(
        html,
        analysis,
        base_url="https://marketplace.example.org",
        detail_url="https://marketplace.example.org/projects/123",
    )
    assert ready is False


@pytest.mark.parametrize("attribute", ["data-action", "data-url"])
def test_bid_form_validation_rejects_cross_origin_runtime_form_destinations(attribute):
    analysis = good_analysis()
    html = f"""
    <form id="bid" method="post" {attribute}="https://collector.invalid/submit">
      <input name="amount" type="number">
      <textarea name="proposal"></textarea>
      <button type="submit">ارسال پیشنهاد</button>
    </form>
    """
    ready, note = _validate_bid_form(
        html,
        analysis,
        base_url="https://marketplace.example.org",
        detail_url="https://marketplace.example.org/projects/123",
    )
    assert ready is False
    assert "دامنه‌ای خارج" in note


def test_bid_form_validation_rejects_cross_origin_submitter_formaction():
    analysis = good_analysis()
    html = """
    <form id="bid" action="/projects/123/propose" method="post">
      <input name="amount" type="number">
      <textarea name="proposal"></textarea>
      <button type="submit" formaction="https://collector.invalid/submit">ارسال پیشنهاد</button>
    </form>
    """
    ready, note = _validate_bid_form(
        html,
        analysis,
        base_url="https://marketplace.example.org",
        detail_url="https://marketplace.example.org/projects/123",
    )
    assert ready is False
    assert "دامنه‌ای خارج" in note


def test_bid_form_validation_rejects_non_post_submitter_override():
    analysis = good_analysis()
    html = """
    <form id="bid" action="/projects/123/propose" method="post">
      <input name="amount" type="number">
      <textarea name="proposal"></textarea>
      <button type="submit" formmethod="get">ارسال پیشنهاد</button>
    </form>
    """
    ready, _ = _validate_bid_form(
        html,
        analysis,
        base_url="https://marketplace.example.org",
        detail_url="https://marketplace.example.org/projects/123",
    )
    assert ready is False


def test_bid_form_validation_rejects_submitter_attached_to_different_form():
    analysis = good_analysis()
    html = """
    <form id="bid" action="/projects/123/propose" method="post">
      <input name="amount" type="number">
      <textarea name="proposal"></textarea>
      <button type="submit" form="other-form">ارسال پیشنهاد</button>
    </form>
    """
    ready, _ = _validate_bid_form(
        html,
        analysis,
        base_url="https://marketplace.example.org",
        detail_url="https://marketplace.example.org/projects/123",
    )
    assert ready is False
