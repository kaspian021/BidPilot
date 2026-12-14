"""Step 6: the Telegram layer — three doors, short cards, a draft that never sends."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from bidpilot import bot as bot_module
from bidpilot.bot import BotService
from bidpilot.bot_menu import draft_text, home_keyboard, home_text, money
from bidpilot.config import load_config
from bidpilot.models import Budget, Project
from bidpilot.settings_store import SettingsStore, get_store, reset_store_cache

ROOT = Path(__file__).resolve().parents[1]
CONFIG = str(ROOT / "config" / "config.yaml")


class FakeAPI:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict | None]] = []
        self.edited: list[str] = []
        self.edited_markup: list[dict | None] = []
        self.answered: list[str] = []
        self.events: list[str] = []
        self._next_id = 1

    async def send_message(self, chat_id, text, *, reply_markup=None, parse_mode="HTML"):
        self.sent.append((str(chat_id), text, reply_markup))
        self.events.append("send")

    async def answer_callback(self, callback_id, text=""):
        self.answered.append(callback_id)
        self.events.append("answer")

    async def delete_message(self, chat_id, message_id):
        return None

    async def call(self, method, **params):
        if method == "sendMessage":
            self.sent.append((str(params["chat_id"]), params["text"], params.get("reply_markup")))
            self.events.append("send")
            self._next_id += 1
            return {"message_id": self._next_id}
        if method == "editMessageText":
            self.edited.append(params["text"])
            self.edited_markup.append(params.get("reply_markup"))
            self.events.append("edit")
            return {"message_id": params.get("message_id")}
        return {}

    @property
    def last_text(self) -> str:
        return self.sent[-1][1] if self.sent else ""

    @property
    def all_text(self) -> str:
        return "\n".join(text for _, text, _ in self.sent) + "\n" + "\n".join(self.edited)


def make_service(tmp_path, monkeypatch) -> tuple[BotService, FakeAPI, SettingsStore]:
    monkeypatch.setenv("BIDPILOT_SETTINGS_FILE", str(tmp_path / "settings.json"))
    reset_store_cache()
    store = get_store()
    store.set("telegram.chat_ids", ["777"])
    store.set("profile.display_name", "علی")
    store.set("users.777.profile.skills", ["Python", "Django"])
    store.set("users.777.profile.stack", ["Python", "Django"])
    store.set("users.777.llm.provider", "groq")
    store.set("users.777.llm.api_key", "test-key-123")
    store.set("users.777.llm.verified", True)
    store.set("users.777.onboarding.profile_skipped", True)
    api = FakeAPI()
    service = BotService(store, api, config_path=CONFIG)
    return service, api, store


def callback(data: str) -> dict:
    return {
        "update_id": 1,
        "callback_query": {"id": f"cb-{data}", "data": data, "message": {"chat": {"id": 777}}},
    }


def test_profile_setup_saves_each_answer_under_the_user(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    store.delete("users.777.profile.skills")
    store.delete("users.777.profile.stack")

    asyncio.run(service.handle_update(callback("profile:setup")))
    assert "حوزه" in api.last_text
    assert "profile:field:app" in str(api.sent[-1][2])

    asyncio.run(service.handle_update(callback("profile:field:app")))
    assert "مهارت‌هات" in api.last_text

    asyncio.run(service.handle_update({"message": {"chat": {"id": 777}, "text": "Flutter، Dart"}}))
    asyncio.run(service.handle_update({"message": {"chat": {"id": 777}, "text": "VS Code, Git"}}))
    asyncio.run(service.handle_update({"message": {"chat": {"id": 777}, "text": "3"}}))
    asyncio.run(service.handle_update({"message": {"chat": {"id": 777}, "text": "برنامه‌نویس موبایل"}}))
    asyncio.run(service.handle_update(callback("profile:skip")))

    assert store.get("users.777.profile.skills") == ["Flutter", "Dart"]
    assert store.get("users.777.profile.stack") == ["VS Code", "Git"]
    assert store.get("users.777.profile.years_experience") == 3
    assert store.get("users.777.profile.fields") == ["📱 اپلیکیشن موبایل"]
    assert store.get("profile.skills") is None  # nothing personal in the shared record
    assert "پروفایل ذخیره شد" in api.last_text


async def test_a_new_user_is_told_to_register_skills_before_matching(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    store.delete("users.777.profile.skills")
    store.delete("users.777.profile.stack")

    await service.handle_update(callback("menu:accounts"))
    assert "مهارتی ثبت نشده" in api.last_text
    assert "profile:setup" in str(api.sent[-1][2])

    await service.handle_update(callback("jobs:board:jobvision"))
    assert "اول مهارت‌هات رو ثبت کن" in api.all_text
    assert "profile:setup" in str(api.edited_markup[-1])
    _ = api.answered


def test_new_user_cannot_fetch_marketplace_projects_before_registering_skills(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    store.delete("users.777.profile.skills")
    store.delete("users.777.profile.stack")

    def unexpected_source(*args, **kwargs):
        raise AssertionError("a source must not be created before this user registers skills")

    monkeypatch.setattr("bidpilot.sources.create_source", unexpected_source)
    asyncio.run(service.handle_update(callback("projects:site:parscoders")))

    assert "اول مهارت‌هات رو ثبت کن" in "\n".join(api.edited)
    assert "profile:setup" in str(api.edited_markup[-1])


def test_marketplace_source_and_project_filter_use_the_active_user(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    from bidpilot.per_user import current_chat_id

    class Source:
        async def fetch_projects(self):
            assert current_chat_id.get() == "777"
            return [
                Project(
                    source="parscoders",
                    external_id="match",
                    title="ساخت API با Django",
                    url="https://parscoders.com/project/match",
                    skills=["Django"],
                    budget=Budget(min=1_000_000, max=2_000_000),
                ),
                Project(
                    source="parscoders",
                    external_id="other",
                    title="طراحی لوگو",
                    url="https://parscoders.com/project/other",
                    skills=["Photoshop"],
                    budget=Budget(min=1_000_000, max=2_000_000),
                ),
            ]

        async def aclose(self):
            assert current_chat_id.get() == "777"

    def create_source(*args, **kwargs):
        assert current_chat_id.get() == "777"
        return Source()

    monkeypatch.setattr("bidpilot.sources.create_source", create_source)
    asyncio.run(service.handle_update(callback("projects:site:parscoders")))

    project_buttons = str(api.sent[-1][2])
    assert "ساخت API با Django" in project_buttons
    assert "طراحی لوگو" not in project_buttons
    assert "draft:open:0" in project_buttons
    assert current_chat_id.get() is None


def test_start_shows_three_short_doors(tmp_path, monkeypatch):
    service, api, _store = make_service(tmp_path, monkeypatch)

    asyncio.run(service.handle_update({"message": {"chat": {"id": 777}, "text": "/start"}}))

    assert "پروژه‌ها" in api.last_text
    assert "آگهی‌های شغلی" in api.last_text
    assert "حساب‌های من" in api.last_text
    assert api.last_text.count("\n") <= 8
    buttons = str(api.sent[-1][2])
    assert "menu:projects" in buttons and "menu:jobs" in buttons and "menu:accounts" in buttons


def test_home_keyboard_has_exactly_the_three_doors_plus_help():
    rows = home_keyboard()["inline_keyboard"]
    data = [row[0]["callback_data"] for row in rows]
    assert data[:3] == ["menu:projects", "menu:jobs", "menu:accounts"]
    assert home_text().count("\n") < 10


def test_callback_is_answered_before_the_slow_work(tmp_path, monkeypatch):
    service, api, _store = make_service(tmp_path, monkeypatch)
    order: list[str] = []

    async def slow(chat_id, name):
        order.append("work")

    monkeypatch.setattr(service, "_show_board_jobs", slow)
    monkeypatch.setattr(api, "answer_callback", lambda cb, text="": _record(api, order, cb))

    asyncio.run(service.handle_update(callback("jobs:board:jobvision")))

    assert order == ["answered", "work"]


async def _record(api, order, cb):
    api.answered.append(cb)
    order.append("answered")


def test_jobs_menu_shows_a_disabled_board_as_disabled(tmp_path, monkeypatch):
    service, api, _store = make_service(tmp_path, monkeypatch)
    real_entry = service._job_entry

    def fake_entry(name):
        entry = real_entry(name)
        if name == "jobinja" and entry is not None:
            entry.enabled = False
        return entry

    monkeypatch.setattr(service, "_job_entry", fake_entry)
    asyncio.run(service.handle_update(callback("menu:jobs")))

    assert "خاموش" in api.last_text
    assert "jobs:off:jobinja" in str(api.sent[-1][2])
    assert "jobs:board:jobvision" in str(api.sent[-1][2])


def test_tapping_a_disabled_board_explains_why(tmp_path, monkeypatch):
    service, api, _store = make_service(tmp_path, monkeypatch)
    real_entry = service._job_entry

    def fake_entry(name):
        entry = real_entry(name)
        if name == "jobinja" and entry is not None:
            entry.enabled = False
        return entry

    monkeypatch.setattr(service, "_job_entry", fake_entry)
    asyncio.run(service.handle_update(callback("jobs:off:jobinja")))

    assert "خاموش" in api.last_text
    assert len(api.sent) == 1


def test_accounts_show_state_and_a_login_button_per_site(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    store.set("users.777.credentials.parscoders.cookie", "PHPSESSID=x")
    store.set("users.777.credentials.parscoders.verified", True)
    store.set("users.777.credentials.parscoders.verified_method", "browser_login")

    asyncio.run(service.handle_update(callback("menu:accounts")))

    assert "متصل" in api.last_text
    assert "نیاز به ورود" in api.last_text
    keyboard = str(api.sent[-1][2])
    assert "login:parscoders" in keyboard
    assert "login:ponisha" in keyboard


def test_job_board_cards_have_the_four_fields_and_a_link(tmp_path, monkeypatch):
    service, api, _store = make_service(tmp_path, monkeypatch)

    class Board:
        async def fetch_jobs(self, limit):
            from bidpilot.sources.jobs_api import JobPosting

            return [
                JobPosting(
                    site="jobvision",
                    external_id="1",
                    title="برنامه‌نویس پایتون",
                    company="شرکت الف",
                    city="تهران",
                    url="https://jobvision.ir/jobs/1/x",
                    skills="Django",
                )
            ]

        async def aclose(self):
            return None

    monkeypatch.setattr("bidpilot.sources.jobs_api.create_job_board", lambda *a, **k: Board())
    asyncio.run(service.handle_update(callback("jobs:board:jobvision")))

    card = next(text for text in api.edited + [t for _, t, _ in api.sent] if "برنامه‌نویس" in text)
    assert "شرکت الف" in card and "تهران" in card
    assert "امتیاز" in card and "django" in card
    assert "https://jobvision.ir/jobs/1/x" in str(api.sent[-1][2])
    assert "apply" not in str(api.sent[-1][2]).lower()


def test_projects_then_a_draft_with_every_field(tmp_path, monkeypatch):
    service, api, _store = make_service(tmp_path, monkeypatch)

    class Source:
        async def fetch_projects(self):
            return [
                Project(
                    source="parscoders",
                    external_id="621237",
                    title="ساخت ربات فروشگاهی",
                    url="https://parscoders.com/project/621237",
                    budget=Budget(min=10_000_000, max=20_000_000),
                    skills=["Python", "Django"],
                )
            ]

        def site_config(self):
            return {
                "proposal": {"days": {"default": 14, "max": 60}},
                "bid": {"valid_days": 7},
            }

        async def aclose(self):
            return None

    monkeypatch.setattr("bidpilot.sources.create_source", lambda *a, **k: Source())
    asyncio.run(service.handle_update(callback("projects:site:parscoders")))
    assert "draft:open:0" in str(api.sent[-1][2])

    asyncio.run(service.handle_update(callback("draft:open:0")))
    text = api.last_text
    assert "ساخت ربات فروشگاهی" in text
    assert "پارس‌کدرز" in text
    assert "تومان" in text
    assert "تحویل: 10 روز" in text
    assert "اعتبار پیشنهاد: 7 روز" in text
    assert "سپرده:" in text and "تضمین:" in text
    assert "اول جریان" in text or "اول ساختار" in text
    assert "<pre>" in text  # long-press copies the draft itself
    assert "بودجه" in text  # the one-line price reason
    keyboard = str(api.sent[-1][2])
    assert "draft:edit" in keyboard and "draft:again" in keyboard and "draft:confirm" in keyboard


def test_draft_text_uses_persian_separators():
    text = draft_text(
        {
            "site_label": "پونیشا",
            "title": "پروژه",
            "amount": 12_500_000,
            "days": 10,
            "valid_days": 7,
            "escrow_percent": 20,
            "guarantee_percent": 10,
            "message": "سلام",
        }
    )
    assert money(12_500_000) == "۱۲٬۵۰۰٬۰۰۰ تومان" or money(12_500_000) == "12٬500٬000 تومان"
    assert "تومان" in text and "۱۰٬" not in text  # digits stay Latin, separators are Persian


def test_confirm_reports_nothing_was_sent_and_calls_no_submit(tmp_path, monkeypatch):
    service, api, _store = make_service(tmp_path, monkeypatch)
    service._drafts["777"] = {
        "site": "parscoders",
        "site_label": "پارس‌کدرز",
        "title": "ساخت ربات",
        "message": "سلام",
        "amount": 1000,
        "days": 7,
        "valid_days": 7,
    }
    calls: list[str] = []

    def forbidden(*args, **kwargs):
        calls.append("submit")
        raise AssertionError("submit must never be called from the test approval")

    from bidpilot.sources.parscoders.adapter import ParscodersSource

    monkeypatch.setattr(ParscodersSource, "submit_bid", forbidden)
    asyncio.run(service.handle_update(callback("draft:confirm")))

    assert "ارسال واقعی خاموش است" in api.last_text
    assert "پارس‌کدرز" in api.last_text and "ساخت ربات" in api.last_text
    assert calls == []


def test_edit_replaces_the_text_and_keeps_the_keyboard(tmp_path, monkeypatch):
    service, api, _store = make_service(tmp_path, monkeypatch)
    service._drafts["777"] = {
        "site": "parscoders",
        "site_label": "پارس‌کدرز",
        "title": "پروژه",
        "message": "متن قدیمی",
        "amount": 1000,
        "days": 7,
        "valid_days": 7,
    }
    asyncio.run(service.handle_update(callback("draft:edit")))
    assert "متن تازهٔ پیشنهاد" in api.last_text

    asyncio.run(service.handle_update({"message": {"chat": {"id": 777}, "text": "متن تازه"}}))
    assert "متن تازه" in api.last_text
    assert "draft:confirm" in str(api.sent[-1][2])


def test_edit_falls_back_to_no_network_when_playwright_is_absent(tmp_path, monkeypatch):
    from bidpilot import login_broker

    service, api, _store = make_service(tmp_path, monkeypatch)

    async def unavailable(url, headed):
        raise RuntimeError("Playwright نصب نیست")

    monkeypatch.setattr(login_broker, "_playwright_page", unavailable)
    asyncio.run(service.handle_update(callback("login:parscoders")))

    assert "❌" in api.last_text or "در دسترس" in api.last_text
    assert api.answered


def test_the_shipped_menu_never_calls_apply_or_submit(tmp_path, monkeypatch):
    service, api, _store = make_service(tmp_path, monkeypatch)
    touched: list[str] = []

    from bidpilot.sources.jobs_api import JobBoard
    from bidpilot.sources.parscoders.adapter import ParscodersSource

    monkeypatch.setattr(ParscodersSource, "submit_bid", lambda *a, **k: touched.append("submit") or None)
    monkeypatch.setattr(JobBoard, "apply", lambda *a, **k: touched.append("apply") or None)
    monkeypatch.setattr(JobBoard, "_apply", lambda *a, **k: touched.append("apply") or None)

    for data in ("menu:home", "menu:projects", "menu:jobs", "menu:accounts"):
        asyncio.run(service.handle_update(callback(data)))

    assert touched == []


def test_the_jobs_entry_can_be_disabled_in_the_config(tmp_path, monkeypatch):
    service, _api, _store = make_service(tmp_path, monkeypatch)
    cfg = load_config(CONFIG)
    assert cfg.job_source("jobinja").enabled is True
    cfg.jobs = [entry for entry in cfg.jobs if entry.type != "jobinja"]
    assert cfg.job_source("jobinja") is None


@pytest.mark.parametrize("path", ["menu:home", "menu:projects", "menu:jobs", "menu:accounts"])
def test_one_short_message_per_tap(tmp_path, monkeypatch, path):
    service, api, _store = make_service(tmp_path, monkeypatch)
    asyncio.run(service.handle_update(callback(path)))
    assert len(api.sent) <= 2
    assert all(len(text) < 900 for _, text, _ in api.sent)
    _ = bot_module  # the module import is the layer under test
