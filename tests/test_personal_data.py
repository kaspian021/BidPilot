"""Step 8: no person's skills live in shared code or the shared config."""

from __future__ import annotations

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
    files = [
        "config/profile.yaml",
        "config/config.yaml",
        "src/bidpilot/config.py",
        "src/bidpilot/bot.py",
        "src/bidpilot/bot_menu.py",
        "src/bidpilot/onboarding.py",
        "src/bidpilot/profile_store.py",
        "src/bidpilot/proposals/writer.py",
    ]
    personal = (
        "Ali Kaspian",
        "MobileFaceNet",
        "Liveness Detection",
        "پیشرو آتیه",
        "KivyMD",
        "TFLite",
        "علی اقبالی",
        "kaspian021",
    )
    for name in files:
        text = (ROOT / name).read_text(encoding="utf-8")
        for word in personal:
            assert word.casefold() not in text.casefold(), f"{word} in {name}"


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
