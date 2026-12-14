"""Step 8: no person's skills live in shared code or the shared config."""

from __future__ import annotations

import asyncio
from pathlib import Path

from bidpilot.config import Profile, load_config
from bidpilot.job_match import match_jobs, skills_for_user
from bidpilot.models import Budget, Project
from bidpilot.profile_store import (
    has_skills,
    migrate_owner_profile,
    save_user_profile,
    user_profile,
)
from bidpilot.proposals.writer import suggest_price_and_time, write_draft
from bidpilot.settings_store import SettingsStore
from bidpilot.sources.jobs_api import JobPosting

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = {
    "proposal": {"days": {"default": 14, "max": 60}},
    "bid": {"valid_days": 7},
}


def make_project() -> Project:
    return Project(
        source="parscoders",
        external_id="900",
        title="ساخت سایت فروشگاهی",
        url="https://parscoders.com/project/900",
        description="فروشگاه اینترنتی با پنل مدیریت.",
        budget=Budget(min=2_000_000, max=3_000_000),
        skills=["Python", "Django"],
    )


def draft_for(profile: Profile) -> str:
    item = make_project()
    return write_draft(item, profile, suggest_price_and_time(item, SETTINGS, profile)).text


def test_two_users_get_different_matches_and_different_wording(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    save_user_profile(
        store,
        "101",
        first_name="سارا",
        full_name="سارا محمدی",
        role="برنامه‌نویس بک‌اند",
        skills=["Python", "Django"],
        stack=["Django", "PostgreSQL"],
    )
    save_user_profile(
        store,
        "202",
        first_name="رضا",
        full_name="رضا کریمی",
        role="طراح گرافیک",
        skills=["Photoshop", "Illustrator"],
        stack=["Figma"],
    )
    first = user_profile(store, "101")
    second = user_profile(store, "202")
    item = make_project()

    assert writer_matches(item, first) == ("Python", "Django")
    assert writer_matches(item, second) == ()
    first_draft = draft_for(first)
    second_draft = draft_for(second)
    assert "برنامه‌نویس بک‌اند" in first_draft
    assert "Django" in first_draft
    assert "صادقانه" in second_draft and "Photoshop" not in second_draft
    assert first_draft != second_draft


def writer_matches(item, profile):
    from bidpilot.proposals.writer import matched_skills

    return matched_skills(item, profile)


def test_job_matching_uses_only_the_asking_users_skills(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    save_user_profile(store, "1", skills=["Python"], stack=["Django"])
    save_user_profile(store, "2", skills=["Graphic Design"], stack=["Figma"])
    jobs = [JobPosting(site="x", external_id="1", title="برنامه‌نویس Python", skills="Django")]

    assert match_jobs(jobs, skills_for_user(store, "1"))[0].score > 0
    assert match_jobs(jobs, skills_for_user(store, "2"))[0].score == 0


def test_a_new_user_has_no_skills_and_is_told_to_register(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    profile = user_profile(store, "new-user")
    assert profile.skills == [] and profile.stack == []
    assert not has_skills(profile)
    assert skills_for_user(store, "new-user") == []
    assert match_jobs([JobPosting(site="x", external_id="1", title="Python")], [])[0].score == 0

    draft = draft_for(profile)
    assert "اول مهارت‌هات رو ثبت کن" in draft
    assert "تحویل می‌دهم" not in draft


def test_shared_default_profile_is_empty(monkeypatch, tmp_path):
    monkeypatch.setenv("BIDPILOT_SETTINGS_FILE", str(tmp_path / "settings.json"))
    from bidpilot.settings_store import reset_store_cache

    reset_store_cache()
    cfg = load_config(ROOT / "config" / "config.yaml")
    assert cfg.profile.skills == []
    assert cfg.profile.stack == []
    assert cfg.profile.first_name == ""
    assert any("مهارتی ثبت نشده" in issue for issue in cfg.profile.problems())


def test_shared_files_have_no_personal_values():
    personal = (
        "Ali Kaspian",
        "MobileFaceNet",
        "Liveness Detection",
        "پیشرو آتیه",
        "KivyMD",
        "TFLite",
        "علی اقبالی",
    )
    shared_files = [
        *(ROOT / "src" / "bidpilot").rglob("*.py"),
        *(ROOT / "config").rglob("*.yaml"),
        *(ROOT / "config").rglob("*.yml"),
    ]
    for path in shared_files:
        text = path.read_text(encoding="utf-8")
        for word in personal:
            assert word.casefold() not in text.casefold(), f"{word} in {path.relative_to(ROOT)}"



def test_new_telegram_user_cannot_consume_legacy_global_profile_import(tmp_path):
    from bidpilot.profile_import import pending_import, run_pending_import

    store = SettingsStore(tmp_path / "settings.json")
    legacy_pending = {"type": "url", "value": "https://github.com/legacy-owner"}
    store.set("profile.import_pending", legacy_pending)

    result = asyncio.run(run_pending_import(store, chat_id="new-user"))

    assert result is None
    assert store.get("profile.import_pending") == legacy_pending
    assert pending_import(store, chat_id="new-user", include_global=False) is None


def test_owner_profile_migrates_once(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    store.set("telegram.chat_ids", ["777"])
    store.set("profile.first_name", "صاحب")
    store.set("profile.full_name", "صاحب ربات")
    store.set("profile.role", "برنامه‌نویس")
    store.set("profile.stack", ["Django", "React"])
    store.set("profile.highlights", ["یک پروژه واقعی"])

    assert migrate_owner_profile(store) is True
    profile = user_profile(store, "777")
    assert profile.stack == ["Django", "React"]
    assert profile.skills == ["Django", "React"]
    assert profile.full_name == "صاحب ربات"
    # A different user gets nothing from that migration.
    assert user_profile(store, "888").stack == []
    # Running again does not overwrite later edits.
    save_user_profile(store, "777", skills=["فقط مهارت تازه"])
    assert migrate_owner_profile(store) is False
    assert user_profile(store, "777").skills == ["فقط مهارت تازه"]


def test_legacy_yaml_profile_moves_only_to_the_owner_and_is_removed_from_shared_config(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config_path = config_dir / "config.yaml"
    config_path.write_text(
        "pricing:\n  default_amount: 2500000\nfilters:\n  skill_keywords: [Python, Django]\n",
        encoding="utf-8",
    )
    (config_dir / "profile.yaml").write_text(
        "first_name: مالک\n"
        "full_name: مالک قدیمی\n"
        "role: توسعه‌دهنده وب\n"
        "years_experience: 7\n"
        "skills: [Python, Django]\n"
        "stack: [PostgreSQL, Docker]\n"
        "intro: معرفی قدیمی\n"
        "proof: نمونه‌کار قدیمی\n",
        encoding="utf-8",
    )
    store = SettingsStore(tmp_path / "settings.json")
    store.set("telegram.chat_ids", ["7001"])

    cfg = load_config(config_path, store=store)
    owner = user_profile(store, "7001")
    other = user_profile(store, "7002")

    assert owner.full_name == "مالک قدیمی"
    assert owner.skills == ["Python", "Django"]
    assert owner.stack == ["PostgreSQL", "Docker"]
    assert owner.default_amount == 2_500_000
    assert owner.intro == "معرفی قدیمی"
    assert owner.proof == "نمونه‌کار قدیمی"
    assert other.skills_all == []
    assert cfg.profile.skills_all == []
    assert store.get("profile.skills") is None
    assert store.get("profile.stack") is None
    assert store.get("pricing.default_amount") is None
    assert store.get("filters.skill_keywords") is None
    assert store.get("users.7001.filters.skill_keywords") == ["Python", "Django"]


def test_applying_a_new_user_config_discards_a_preexisting_profile(tmp_path):
    from bidpilot.config import AppConfig
    from bidpilot.per_user import apply_per_user_config

    store = SettingsStore(tmp_path / "settings.json")
    cfg = AppConfig()
    cfg.profile = Profile(
        first_name="نام قبلی",
        full_name="پروفایل قبلی",
        role="برنامه‌نویس",
        skills=["Python"],
        stack=["Django"],
    )

    apply_per_user_config(store, "new-user", cfg)

    assert cfg.profile.full_name == ""
    assert cfg.profile.skills_all == []
    assert cfg.pricing["default_amount"] == 0
    assert cfg.filters.skill_keywords == []


def test_per_user_pricing_and_tone_apply_even_without_an_llm_provider(tmp_path):
    from bidpilot.config import AppConfig
    from bidpilot.per_user import apply_per_user_config

    store = SettingsStore(tmp_path / "settings.json")
    save_user_profile(store, "alice", skills=["Python"], default_amount=1_250_000)
    store.set("users.alice.pricing.bid_percent", 45)
    store.set("users.alice.pricing.strategy", "budget_ratio")
    store.set("users.alice.proposal.tone", "رسمی و کوتاه")
    store.set("users.alice.proposal.style_instructions", "از ادعاهای اضافه پرهیز کن")
    cfg = AppConfig()
    cfg.profile = Profile(first_name="پروفایل اشتراکی", skills=["React"])
    cfg.pricing["ratio"] = 0.9
    cfg.proposal.tone = "لحن اشتراکی"

    apply_per_user_config(store, "alice", cfg)

    assert cfg.profile.skills_all == ["Python"]
    assert cfg.profile.default_amount == 1_250_000
    assert cfg.pricing["ratio"] == 0.45
    assert cfg.pricing["strategy"] == "budget_ratio"
    assert cfg.proposal.tone == "رسمی و کوتاه"
    assert cfg.proposal.style_instructions == "از ادعاهای اضافه پرهیز کن"
