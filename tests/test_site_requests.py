"""User add-requests: parsing, scenario assessment, quota, scaffold."""

import asyncio

import pytest

import bidpilot.site_registry as sr
import bidpilot.site_requests as sreq
from bidpilot.site_registry import SiteRegistryStore

USER = "555"


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("BIDPILOT_SITE_REGISTRY_DIR", str(tmp_path / "registry"))
    sr.reset_site_registry_cache()
    yield SiteRegistryStore()
    sr.reset_site_registry_cache()


@pytest.mark.parametrize(
    "raw,name,url",
    [
        ("پونیشا | https://ponisha.ir", "پونیشا", "https://ponisha.ir"),
        ("https://ponisha.ir | پونیشا", "پونیشا", "https://ponisha.ir"),
        ("پونیشا https://ponisha.ir/", "پونیشا", "https://ponisha.ir/"),
        ("https://marketsite.ir", "", "https://marketsite.ir"),
    ],
)
def test_parse_request_forms(raw, name, url):
    assert sreq.parse_request(raw) == (name, url)


def test_parse_request_without_link_is_friendly_error():
    with pytest.raises(ValueError, match="لینک"):
        sreq.parse_request("فقط یه اسم")


class FakeLLM:
    def __init__(self, payload=None, error=None):
        self.payload, self.error = payload, error

    async def complete(self, system, user, max_tokens=0):
        if self.error:
            raise RuntimeError(self.error)
        import json
        from types import SimpleNamespace

        return SimpleNamespace(text=json.dumps(self.payload))


HOME = "<html><head><title>x</title></head><body><a href='/projects'>پروژه‌ها</a> فریلنسر پروژه</body></html>"


@pytest.fixture
def offline(monkeypatch):
    async def fake_resolve(host):
        return {"93.184.216.34"}

    async def fake_fetch(client, url, base):
        return HOME

    monkeypatch.setattr(sreq, "_resolve_public_host", fake_resolve)
    monkeypatch.setattr(sreq, "_fetch_public_html", fake_fetch)


def _run(llm):
    return asyncio.run(sreq.classify_site("https://marketsite.ir", llm))


def test_unrelated_site_is_rejected_before_admin(offline):
    llm = FakeLLM({"is_freelance_marketplace": False, "confidence": 0.9, "reason_if_rejected": "فروشگاه است"})
    with pytest.raises(sreq.SiteRejected, match="فریلنسری"):
        _run(llm)


def test_unsafe_or_low_confidence_site_is_rejected(offline):
    with pytest.raises(sreq.SiteRejected):
        _run(FakeLLM({"is_freelance_marketplace": True, "confidence": 0.95, "unsafe": True}))
    with pytest.raises(sreq.SiteRejected):
        _run(FakeLLM({"is_freelance_marketplace": True, "confidence": 0.4}))


def test_good_site_passes_with_report_for_admin(offline):
    report = _run(FakeLLM({"is_freelance_marketplace": True, "confidence": 0.9, "summary": "بازار پروژه"}))
    assert report["verdict"] == "looks_ok" and report["checked_by"] == "requester_ai"


def test_provider_errors_propagate_for_friendly_handling(offline):
    with pytest.raises(RuntimeError, match="insufficient_quota"):
        _run(FakeLLM(error="insufficient_quota: You exceeded your current quota"))


def test_llm_help_classifies_and_offers_optional_panel():
    from bidpilot import llm_help

    assert llm_help.classify("Error 429 rate limit per minute") == "rate"
    assert llm_help.classify("insufficient_quota billing") == "quota"
    assert llm_help.classify("401 invalid api key") == "auth"
    assert llm_help.classify("403 Forbidden") == "blocked"
    text = llm_help.user_message("insufficient_quota")
    assert "اعتبار" in text and "/llm" in text and "اجباری نیست" in text
    assert "insufficient_quota" not in text
    assert llm_help.keyboard("insufficient_quota")["inline_keyboard"][0][0]["callback_data"] == "cmd:llm"


def test_request_never_usable_and_quota_and_duplicates(registry):
    report = {"verdict": "unavailable", "headline": "x"}
    first = registry.create_request("https://marketsite.ir", name="مارکت", requested_by=USER, report=report)
    assert first["status"] == "pending_review" and first["analysis"] == {}
    assert registry.approved() == []
    with pytest.raises(ValueError, match="قبلاً"):
        registry.create_request("https://marketsite.ir", name="x", requested_by="9", report=report)
    for host in ("alpha.ir", "beta.ir"):
        registry.create_request(f"https://{host}", name=host, requested_by=USER, report=report)
    with pytest.raises(ValueError, match="درخواست باز"):
        registry.create_request("https://gamma.ir", name="g", requested_by=USER, report=report)


def test_admin_report_and_scaffold(registry, tmp_path):
    record = registry.create_request(
        "https://marketsite.ir",
        name="مارکت",
        requested_by=USER,
        report={"verdict": "needs_review", "headline": "h", "reasons": ["r1"]},
    )
    text = sreq.admin_report_text(record)
    assert "نیاز به بررسی" in text and "r1" in text
    kb = sreq.admin_detail_keyboard(record)
    assert any("site-review:accept:" in b["callback_data"] for row in kb["inline_keyboard"] for b in row)

    created = sreq.scaffold_site_package(record, tmp_path)
    assert len(created) == 3
    adapter = (tmp_path / "marketsite_ir" / "adapter.py").read_text(encoding="utf-8")
    compile(adapter, "adapter.py", "exec")
    assert '@register_source("marketsite-ir")' in adapter
    with pytest.raises(FileExistsError):
        sreq.scaffold_site_package(record, tmp_path)


def test_integration_prompt_is_complete(registry):
    record = registry.create_request(
        "https://marketsite.ir",
        name="مارکت",
        requested_by=USER,
        report={"verdict": "looks_ok", "confidence": 0.9, "summary": "s", "signals": ["قوانین"]},
    )
    prompt = sreq.integration_prompt(record)
    for needle in (
        "marketsite-ir",
        "site-scaffold",
        "config.yaml",
        "pytest",
        "ruff",
        "passwords",
        "docs/ADD_A_SOURCE.md",
    ):
        assert needle in prompt
    assert "site-review:guide" in str(sreq.admin_list_keyboard([record]))


def test_ai_keys_are_never_shared_between_users(tmp_path):
    """Each user's work may only use that user's own key; the bot owns none."""
    from types import SimpleNamespace

    from bidpilot.config import Secrets
    from bidpilot.per_user import enforce_user_llm
    from bidpilot.settings_store import SettingsStore

    store = SettingsStore(tmp_path / "s.db") if hasattr(SettingsStore, "__init__") else None
    cfg = SimpleNamespace(
        llm=SimpleNamespace(provider="groq", base_url="", model="", fallbacks=["openrouter"])
    )
    system = Secrets(llm_api_key="SYSTEM-KEY", llm_keys={"groq": "SYSTEM-KEY", "openrouter": "SYSTEM-2"})

    # a user without a key gets no AI at all (not the system's, not another user's)
    out = enforce_user_llm(cfg, system, store, "111")
    assert out.llm_keys == {} and out.llm_api_key is None and cfg.llm.fallbacks == []


def test_each_user_gets_only_their_own_key(tmp_path):
    from types import SimpleNamespace

    from bidpilot.config import Secrets
    from bidpilot.per_user import enforce_user_llm, update_user
    from bidpilot.settings_store import SettingsStore

    store = SettingsStore(tmp_path / "s.db")
    update_user(store, "1", {"llm.provider": "groq", "llm.api_key": "KEY-ONE"})
    update_user(store, "2", {"llm.provider": "openrouter", "llm.api_key": "KEY-TWO"})
    system = Secrets(llm_api_key="SYSTEM", llm_keys={"groq": "SYSTEM", "openrouter": "SYSTEM"})

    def cfg():
        return SimpleNamespace(
            llm=SimpleNamespace(provider="groq", base_url="", model="", fallbacks=["openrouter"])
        )

    one = enforce_user_llm(cfg(), system, store, "1")
    two = enforce_user_llm(cfg(), system, store, "2")
    assert one.llm_keys == {"groq": "KEY-ONE"} and one.llm_api_key == "KEY-ONE"
    assert two.llm_keys == {"openrouter": "KEY-TWO"} and two.llm_api_key == "KEY-TWO"
    assert "SYSTEM" not in str(one.llm_keys) + str(two.llm_keys)
