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


def test_assess_without_llm_still_yields_a_report():
    analysis, report = asyncio.run(sreq.assess_request("https://marketsite.ir", None))
    assert analysis is None and report["verdict"] == "unavailable"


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
