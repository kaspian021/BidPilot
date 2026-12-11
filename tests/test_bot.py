import shutil
from pathlib import Path

from bidpilot.bot import BotService
from bidpilot.config import reset_secret_cache
from bidpilot.onboarding import TONE_CHOICES
from bidpilot.settings_store import SettingsStore, get_store, reset_store_cache

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "123456789:AAHabcdefghijklmnopqrstuvwxyz012345"


class FakeAPI:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict | None]] = []
        self.answered: list[str] = []
        self.deleted: list[tuple[str, int | str]] = []

    async def send_message(self, chat_id, text, *, reply_markup=None, parse_mode="HTML"):
        self.sent.append((str(chat_id), text, reply_markup))

    async def answer_callback(self, callback_id, text=""):
        self.answered.append(callback_id)

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((str(chat_id), message_id))

    @property
    def last_text(self) -> str:
        return self.sent[-1][1] if self.sent else ""


def message(chat_id: int, text: str, message_id: int = 1) -> dict:
    return {
        "update_id": 1,
        "message": {"chat": {"id": chat_id}, "message_id": message_id, "text": text},
    }


def _seed_per_user_llm(store, chat_id="777"):
    # Seed per-user LLM as verified to bypass onboarding gate in legacy tests
    store.set(f"users.{chat_id}.llm.provider", "groq")
    store.set(f"users.{chat_id}.llm.api_key", "test-key-123")
    store.set(f"users.{chat_id}.llm.model", "openai/gpt-oss-120b")
    store.set(f"users.{chat_id}.llm.verified", True)
    store.set(f"users.{chat_id}.onboarding.profile_skipped", True)


def make_service(tmp_path, monkeypatch) -> tuple[BotService, FakeAPI, SettingsStore]:
    monkeypatch.setenv("BIDPILOT_SETTINGS_FILE", str(tmp_path / "data" / "settings.json"))
    reset_store_cache()
    reset_secret_cache()
    store = get_store()
    api = FakeAPI()
    service = BotService(store, api, config_path=str(ROOT / "config" / "config.yaml"))
    return service, api, store


async def test_manual_site_cookie_is_deleted_from_telegram_before_persistence(tmp_path, monkeypatch):
    from bidpilot.onboarding import site_cookie_questions
    from bidpilot.per_user import get_user, set_user

    service, api, store = make_service(tmp_path, monkeypatch)
    store.set("telegram.chat_ids", ["777"])
    set_user(store, "777", "marketplace.login_site", "ponisha")

    async def fake_post_setup(chat_id, *, site=None, login_wizard=None):
        assert site == "ponisha"
        return True

    monkeypatch.setattr(service, "_post_setup", fake_post_setup)
    await service._start_flow("777", "market_login_cookie", site_cookie_questions(store, "777", "ponisha"))
    await service.handle_update(message(777, "sessionid=private-cookie-value", 4242))

    assert ("777", 4242) in api.deleted
    assert get_user(store, "777", "credentials.ponisha.cookie") == "sessionid=private-cookie-value"
    assert "private-cookie-value" not in " ".join(text for _, text, _ in api.sent)
    # Per-user credential paths are encrypted at rest, even for manually supplied cookies.
    assert "private-cookie-value" not in store.path.read_text(encoding="utf-8")


async def test_first_chat_claims_ownership_and_setup_starts(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)

    await service.handle_update(message(777, "/start"))

    assert store.get_list("telegram.chat_ids") == ["777"]
    assert "خوش آمدی" in api.sent[0][1]
    assert "توکن ربات تلگرام" in api.last_text
    assert api.sent[-1][2] is not None  # cancel keyboard


async def test_other_chats_are_rejected(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    store.set("telegram.chat_ids", ["777"])

    await service.handle_update(message(999, "/status"))

    assert "مجاز نیست" in api.last_text
    assert "999" in api.last_text


async def test_setup_answers_are_saved_and_flow_advances(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    await service.handle_update(message(777, "/start"))
    assert "توکن ربات تلگرام" in api.last_text

    await service.handle_text("777", TOKEN)
    assert store.get("telegram.bot_token") == TOKEN
    assert "هوش مصنوعی" in api.last_text  # moved to the LLM questions

    await service.handle_text("777", "2")  # gemini
    assert store.get("llm.provider") == "gemini"
    from bidpilot.llm_providers import PRESETS

    assert store.get("llm.model") == PRESETS["gemini"].model
    assert "کلید API" in api.last_text

    await service.handle_text("777", "not-a-real-key-needed")
    assert store.get("llm.api_key") == "not-a-real-key-needed"
    assert store.get("llm.keys.gemini") == "not-a-real-key-needed"


async def test_invalid_answer_is_reported_and_question_repeats(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    await service.handle_update(message(777, "/start"))

    await service.handle_text("777", "bad-token")

    assert "فرمت توکن درست نیست" in api.last_text
    assert store.get("telegram.bot_token") is None
    assert "توکن ربات تلگرام" in api.sent[-2][1]


async def test_style_flow_sets_tone_and_instructions(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    store.set("telegram.chat_ids", ["777"])

    await service.handle_command("777", "/style")
    assert "لحنی" in api.last_text
    assert api.sent[-1][2]["inline_keyboard"]

    await service.handle_text("777", "3")  # خودمانی و گرم
    assert store.get("proposal.tone") == TONE_CHOICES[2].value
    assert "دستورهای سبک" in api.last_text

    await service.handle_text("777", "همیشه روی تحویل مرحله‌ای تأکید کن")
    assert store.get("proposal.style_instructions") == "همیشه روی تحویل مرحله‌ای تأکید کن"


async def test_choice_callback_sets_live_mode(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    store.set("telegram.chat_ids", ["777"])
    await service.handle_command("777", "/mode")

    await service.handle_update(
        {
            "update_id": 2,
            "callback_query": {
                "id": "cb-1",
                "data": "ch:0:1",
                "message": {"chat": {"id": 777}},
            },
        }
    )

    assert "cb-1" in api.answered
    assert store.get("runtime.submit_mode") == "live"


async def test_login_method_inline_callback_reaches_active_wizard(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    store.set("telegram.chat_ids", ["777"])

    class FakeWizard:
        def __init__(self):
            self.selected = []

        async def on_text(self, value):
            self.selected.append(value)
            return None

    wizard = FakeWizard()
    service._login_wizards["777"] = wizard

    await service.handle_update(
        {
            "update_id": 3,
            "callback_query": {
                "id": "login-cb",
                "data": "login-method:password",
                "message": {"chat": {"id": 777}},
            },
        }
    )

    assert "login-cb" in api.answered
    assert wizard.selected == ["password"]


async def test_mode_question_writes_into_effective_config(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    store.set("telegram.chat_ids", ["777"])
    await service.handle_command("777", "/mode")
    await service.handle_text("777", "1")

    from bidpilot.config import load_config

    config = load_config(ROOT / "config" / "config.yaml")
    assert config.runtime.live is False


async def test_status_and_settings_mask_secrets(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    store.update(
        {
            "telegram.chat_ids": ["777"],
            "llm.api_key": "super-secret-key-value",
            "proposal.tone": "رسمی و کوتاه",
        }
    )

    await service.handle_command("777", "/status")
    assert "Groq" in api.last_text
    assert "رسمی و کوتاه" in api.last_text

    await service.handle_command("777", "/settings")
    assert "super-secret-key-value" not in api.last_text
    assert "…" in api.last_text


async def test_help_and_unknown_command(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    store.set("telegram.chat_ids", ["777"])

    await service.handle_command("777", "/help")
    assert "/style" in api.last_text

    await service.handle_command("777", "/nope")
    assert "نمی‌شناسم" in api.last_text


async def test_cancel_stops_the_flow(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    await service.handle_update(message(777, "/start"))
    await service.handle_command("777", "/cancel")
    assert "لغو شد" in api.last_text

    await service.handle_text("777", TOKEN)
    assert store.get("telegram.bot_token") is None  # no active flow -> ignored


async def test_preview_generates_a_real_proposal_without_network(tmp_path, monkeypatch):
    workdir = tmp_path / "work"
    workdir.mkdir()
    shutil.copytree(ROOT / "config", workdir / "config")
    monkeypatch.chdir(workdir)
    service, api, store = make_service(tmp_path, monkeypatch)
    store.update({"telegram.chat_ids": ["777"], "marketplace.name": "mock"})

    messages = await service._generate_preview(limit=1)

    proposals = [m for m in messages if "پیش‌نمایش پیشنهاد" in m]
    assert len(proposals) == 1
    assert "تومان" in proposals[0]
    # the real reason the AI was not used is never hidden from the user
    assert any("هوش مصنوعی" in m for m in messages)
    assert Path(workdir / "data").exists()


async def test_preview_survives_a_site_that_never_shows_a_budget(tmp_path, monkeypatch):
    """Ponisha pages often print no budget: with require_budget on, preview must
    still generate a proposal (with the default price + a clear warning) so the
    safety proof can be granted and /run can unlock — instead of the old dead-end
    «هیچ پروژه‌ای از فیلترها نگذشت» loop."""
    from bidpilot.models import Project
    from bidpilot.onboarding import preview_is_fresh
    from bidpilot.sources.mock.adapter import MockSource

    workdir = tmp_path / "work"
    workdir.mkdir()
    shutil.copytree(ROOT / "config", workdir / "config")
    monkeypatch.chdir(workdir)
    service, api, store = make_service(tmp_path, monkeypatch)
    # no telegram.bot_token → the onboarding gate stays open; no LLM key →
    # generation uses the offline template (no network, no retry backoff)
    store.update({"telegram.chat_ids": ["777"], "marketplace.name": "mock"})
    store.set("runtime.submit_mode", "live")

    async def fetch_no_budget(self):
        return [
            Project(
                source="mock",
                external_id="no-budget-1",
                title="پیاده‌سازی API با پایتون",
                description="ساخت API فروشگاه با پایتون و جنگو",
                skills=["Python"],
            )
        ]

    monkeypatch.setattr(MockSource, "fetch_projects", fetch_no_budget)

    await service._cmd_preview("777")

    texts = [text for _, text, _ in api.sent]
    proposals = [t for t in texts if "پیش‌نمایش پیشنهاد" in t]
    assert len(proposals) == 1, texts
    # exactly the marker _cmd_preview looks for before granting the proof
    assert "🧪 <b>پیش‌نمایش پیشنهاد</b>" in proposals[0]
    # the missing budget is explained, not silently guessed
    assert "بودجهٔ این پروژه در سایت اعلام نشده" in proposals[0]
    assert "«بودجه الزامی»" in proposals[0]
    assert not any("هیچ پروژه‌ای از فیلترها نگذشت" in t for t in texts)
    # the whole point of the fix: the proof is granted → /run unlocks
    assert preview_is_fresh(store, chat_id="777")
    assert any("/run در حالت واقعی باز است" in t for t in texts)


async def test_skip_command_answers_optional_question(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    store.set("telegram.chat_ids", ["777"])

    await service.handle_update(message(777, "/style"))
    await service.handle_update(message(777, "/skip"))  # keep the current tone
    assert "دستورهای سبک" in api.last_text

    await service.handle_update(message(777, "/skip"))  # no style instructions
    assert "حداکثر طول" in api.last_text
    assert store.get("proposal.tone") is None


async def test_full_setup_from_telegram_end_to_end(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    await service.handle_update(message(777, "/start"))

    # Setup must hand off to the selected site's AI login flow, not a universal credential form.
    started = []

    async def fake_start(chat_id, site):
        started.append((chat_id, site))

    monkeypatch.setattr(service, "_start_smart_login", fake_start)

    answers = [
        TOKEN,  # telegram bot token
        "1",  # provider: Groq (first free preset)
        "gsk-free-key",  # API key
        "parscoders",  # explicit marketplace id; dynamic registry order is not stable
        "manual",  # profile source: the old manual questions
        "علی",  # first name
        "علی رضایی",  # full name
        "برنامه‌نویس بک‌اند",  # role
        "6",  # years of experience
        "Python, Django",  # stack
        "ربات فروشگاهی, بک‌اند اپلیکیشن",  # highlights
        "/skip",  # portfolio (optional)
        "/skip",  # signature (optional)
        "2",  # tone: رسمی و کوتاه
        "روی تحویل مرحله‌ای تأکید کن",  # style instructions
        "1200",  # max chars
        "60",  # pricing: 60% of the employer's budget
        "1",  # pricing strategy: midpoint
        "نه",  # hide price? no
        "1",  # submit mode: dry run
    ]
    for answer in answers:
        await service.handle_update(message(777, answer))

    assert store.get("setup.completed") is True
    assert store.get("telegram.bot_token") == TOKEN
    assert store.get("llm.provider") == "groq"
    assert store.get("llm.api_key") == "gsk-free-key"
    assert store.get("marketplace.name") == "parscoders"
    assert store.get("profile.full_name") == "علی رضایی"
    assert store.get("proposal.tone") == TONE_CHOICES[1].value
    assert store.get("proposal.style_instructions") == "روی تحویل مرحله‌ای تأکید کن"
    assert store.get("proposal.max_chars") == 1200
    assert store.get("pricing.bid_percent") == 60
    assert store.get("pricing.ratio") == 0.6
    assert store.get("runtime.submit_mode") == "dry_run"
    assert any("تنظیمات ذخیره شد" in text for _, text, _ in api.sent)
    # Initial setup hands off to the selected marketplace's own login analyser.
    assert started == [("777", "parscoders")]
    assert store.get("credentials.parscoders.username") is None
    assert store.get("credentials.parscoders.password") is None


def ready_store(store: SettingsStore) -> None:
    """Everything /run needs, with the site set to mock (no network)."""
    store.update(
        {
            "telegram.bot_token": TOKEN,
            "telegram.chat_ids": ["777"],
            "marketplace.name": "mock",
            "profile.full_name": "علی اقبالی",
            "proposal.tone": "فنی و مستقیم",
        }
    )
    _seed_per_user_llm(store, "777")


async def test_live_run_is_blocked_until_a_preview_or_dry_run(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    ready_store(store)
    store.set("runtime.submit_mode", "live")

    await service.handle_command("777", "/run")

    assert "آزمایش بی‌خطر" in api.last_text
    assert "run:confirm" not in str(api.sent[-1][2])
    assert not service.automation.running


async def test_confirm_callback_is_blocked_too(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    ready_store(store)
    store.set("runtime.submit_mode", "live")

    await service.handle_update(
        {
            "update_id": 2,
            "callback_query": {
                "id": "cb",
                "data": "run:confirm",
                "from": {"id": 777},
                "message": {"chat": {"id": 777}},
            },
        }
    )

    assert "آزمایش بی‌خطر" in api.last_text
    assert not service.automation.running


async def test_a_finished_dry_run_unlocks_live_mode(tmp_path, monkeypatch):
    from bidpilot.onboarding import mark_preview_ok, preview_is_fresh

    service, api, store = make_service(tmp_path, monkeypatch)
    ready_store(store)
    store.set("runtime.submit_mode", "live")
    assert not preview_is_fresh(store, chat_id="777")

    mark_preview_ok(store, "dry_run", chat_id="777")

    assert preview_is_fresh(store, chat_id="777")
    # /status now shows the proof
    await service.handle_command("777", "/status")
    assert "آزمایش بی‌خطر: انجام شده" in api.last_text


async def test_preview_marks_the_proof_for_the_active_site(tmp_path, monkeypatch):
    from bidpilot.onboarding import preview_proof

    service, api, store = make_service(tmp_path, monkeypatch)
    ready_store(store)
    await service.handle_command("777", "/preview")

    proof = preview_proof(store, "777")
    assert proof.get("ok") is True
    assert proof.get("site") == "mock"


async def test_failed_preview_does_not_unlock_live_mode(tmp_path, monkeypatch):
    from bidpilot.onboarding import mark_preview_ok, preview_is_fresh

    service, api, store = make_service(tmp_path, monkeypatch)
    ready_store(store)
    store.set("runtime.submit_mode", "live")
    mark_preview_ok(store, "preview", chat_id="777")
    assert preview_is_fresh(store, chat_id="777")

    async def diagnostic_only(*_args, **_kwargs):
        return ["⚠️ جست‌وجوی سایت انجام نشد؛ فقط پیام تشخیصی."]

    monkeypatch.setattr(service, "_generate_preview", diagnostic_only)
    await service.handle_command("777", "/preview")

    assert not preview_is_fresh(store, chat_id="777")
    assert not preview_is_fresh(store, chat_id="888")
    assert "متن پیشنهاد واقعی تولید نشد" in api.last_text
    assert not any("آزمایش انجام شد" in message for _, message, _ in api.sent)


async def test_filters_command_shows_profile_skills_and_toggles_rules(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    ready_store(store)
    store.set("profile.stack", ["Flutter", "Dart", "FastAPI"])
    store.set("profile.role", "برنامه‌نویس موبایل")

    await service.handle_command("777", "/filters")
    assert "بودجه اجباری" in api.last_text
    assert "flutter" in api.last_text
    assert "تطابق مهارت" in api.last_text

    await service._toggle_filter("777", "budget")
    assert store.get("filters.require_budget") is False
    assert "⬜️" in api.last_text or "✅" in api.last_text

    await service._toggle_filter("777", "derive")
    # an empty list is stored as "removed", which means "rebuild from /profile"
    assert not store.get("filters.skill_keywords")


# ---------------------------------------------------------------------------
# A failed resume import must never look like success, and must be retryable
# ---------------------------------------------------------------------------
def test_pdf_failure_keeps_the_queue_and_offers_a_retry(tmp_path, monkeypatch):
    import asyncio

    from bidpilot.profile_import import pending_import

    service, api, store = make_service(tmp_path, monkeypatch)
    _seed_per_user_llm(store, "777")
    store.update(
        {
            "profile.import_pending": {"type": "file", "value": str(tmp_path / "cv.pdf")},
            "profile.import_error": "pypdf نصب نیست",
        }
    )

    asyncio.run(service.handle_command("777", "/profile", ""))

    text = api.last_text
    assert "ناموفق" in text
    assert "pypdf" in text
    # the retry must not require re-uploading the file
    buttons = [row[0]["callback_data"] for row in api.sent[-1][2]["inline_keyboard"]]
    assert "profile:retry" in buttons
    assert pending_import(store) is not None


def test_profile_retry_runs_the_queued_import_without_a_new_upload(tmp_path, monkeypatch):
    import asyncio

    service, api, store = make_service(tmp_path, monkeypatch)
    store.update(
        {
            "profile.import_pending": {"type": "file", "value": str(tmp_path / "cv.pdf")},
            "profile.import_error": "همین حالا خطا داد",
        }
    )
    called: list[str] = []

    async def fake_import(chat_id: str) -> None:
        called.append(chat_id)

    monkeypatch.setattr(service, "_import_profile_from_pending", fake_import)
    monkeypatch.setattr("bidpilot.deps.has", lambda module: True)

    asyncio.run(
        service.handle_update(
            {
                "update_id": 3,
                "callback_query": {
                    "id": "cb1",
                    "data": "profile:retry",
                    "message": {"chat": {"id": 777}},
                },
            }
        )
    )

    assert called == ["777"]


def test_a_failed_resume_import_does_not_finish_as_success(tmp_path, monkeypatch):
    import asyncio

    service, api, store = make_service(tmp_path, monkeypatch)
    _seed_per_user_llm(store, "777")
    broken = tmp_path / "resume.pdf"
    broken.write_bytes(b"this is definitely not a pdf")
    store.update(
        {
            "users.777.profile.full_name": "Ali Eghbali",
            "users.777.profile.source": "resume",
            "users.777.profile.import_pending": {"type": "file", "value": str(broken)},
        }
    )
    monkeypatch.setattr("bidpilot.deps.has", lambda module: True)

    asyncio.run(service._import_profile_from_pending("777"))

    joined = "\n".join(text for _, text, _ in api.sent)
    assert "PDF" in joined or "پروفایل" in joined
    assert "✅ پروفایل به‌روز شد" not in joined
    assert "✅ ذخیره شد" not in joined
    assert store.get("users.777.profile.import_error")
    assert store.get("users.777.profile.import_pending") == {"type": "file", "value": str(broken)}
    assert store.get("users.777.profile.full_name") == "Ali Eghbali"
    assert broken.exists()
    assert "profile:retry" in str(api.sent[-1][2])


def test_deps_screen_offers_the_running_interpreter(tmp_path, monkeypatch):
    import asyncio

    service, api, store = make_service(tmp_path, monkeypatch)
    monkeypatch.setattr("bidpilot.deps.has", lambda module: False)

    asyncio.run(service.handle_command("777", "/deps", ""))

    text = api.last_text
    assert "pypdf" in text
    assert "python.exe" in text or "python" in text  # exact path, not a bare `pip`
    assert any(row[0]["callback_data"] == "dep:pypdf" for row in api.sent[-1][2]["inline_keyboard"])


def test_the_install_button_actually_installs(tmp_path, monkeypatch):
    import asyncio

    service, api, store = make_service(tmp_path, monkeypatch)
    installed: list[str] = []

    def fake_ensure(module: str, **_kwargs):
        installed.append(module)
        return True, "ok"

    monkeypatch.setattr("bidpilot.deps.ensure", fake_ensure)
    monkeypatch.setattr("bidpilot.deps.has", lambda module: True)

    asyncio.run(
        service.handle_update(
            {
                "update_id": 4,
                "callback_query": {
                    "id": "cb2",
                    "data": "dep:pypdf",
                    "message": {"chat": {"id": 777}},
                },
            }
        )
    )

    assert installed == ["pypdf"]
    assert any("نصب شد" in text for _, text, _ in api.sent)


# ---------------------------------------------------------------------------
# 403 Forbidden (country block) — actionable, not a dead end
# ---------------------------------------------------------------------------
def test_test_command_offers_a_proxy_when_the_ip_is_blocked(tmp_path, monkeypatch):
    import asyncio

    service, api, store = make_service(tmp_path, monkeypatch)
    store.update({"llm.api_key": "gsk_test", "llm.provider": "groq"})

    async def blocked(provider, **_kwargs):
        return False, (
            "سرویس ۴۰۳ Forbidden داد — کلید خراب نیست، اتصال شما رد شده. با VPN/پروکسی تست کن: /proxy"
        )

    monkeypatch.setattr("bidpilot.bot.verify_provider", blocked)

    asyncio.run(service.handle_command("777", "/test", ""))

    assert any("۴۰۳" in text for _, text, _ in api.sent)
    callbacks = [
        row[0]["callback_data"] for _, _, markup in api.sent if markup for row in markup["inline_keyboard"]
    ]
    assert "llm:proxy" in callbacks
    assert "llm:test" in callbacks


def test_proxy_flow_saves_a_usable_address(tmp_path, monkeypatch):
    import asyncio

    service, api, store = make_service(tmp_path, monkeypatch)
    store.set("llm.api_key", "gsk_test")

    asyncio.run(service.handle_command("777", "/proxy", ""))
    assert "پروکسی" in api.last_text

    asyncio.run(service.handle_text("777", "127.0.0.1:10809"))

    assert store.get("llm.proxy") == "http://127.0.0.1:10809"
    joined = "\n".join(text for _, text, _ in api.sent)
    assert "پروکسی ذخیره شد" in joined


def test_proxy_flow_validates_garbage(tmp_path, monkeypatch):
    import asyncio

    service, api, store = make_service(tmp_path, monkeypatch)

    asyncio.run(service.handle_command("777", "/proxy", ""))
    asyncio.run(service.handle_text("777", "ftp://example.com:21"))

    assert store.get("llm.proxy") in (None, "")
    assert "پروکسی" in api.last_text


def test_proxy_off_clears_it(tmp_path, monkeypatch):
    import asyncio

    service, api, store = make_service(tmp_path, monkeypatch)
    store.set("llm.proxy", "http://127.0.0.1:10809")

    asyncio.run(service.handle_command("777", "/proxy", ""))
    asyncio.run(service.handle_text("777", "off"))

    assert store.get("llm.proxy") in (None, "")


def test_a_telegram_outage_does_not_kill_the_command(tmp_path, monkeypatch):
    import asyncio

    from bidpilot.bot import BotAPIError

    service, api, store = make_service(tmp_path, monkeypatch)
    store.set("telegram.chat_ids", ["777"])

    async def dead(*args, **kwargs):
        raise BotAPIError("اتصال به تلگرام برقرار نشد: All connection attempts failed")

    monkeypatch.setattr(service.api, "send_message", dead)

    asyncio.run(service.handle_command("777", "/status", ""))  # must not raise
    assert "All connection attempts failed" in service._last_send_error


async def test_smart_login_collects_values_saves_only_the_session_and_continues(tmp_path, monkeypatch):
    from bidpilot.per_user import get_user
    from bidpilot.sitepath.login_manager import LoginPathManager
    from bidpilot.sitepath.login_runner import LoginOutcome
    from bidpilot.sitepath.login_schema import LoginInput

    service, api, store = make_service(tmp_path, monkeypatch)
    _seed_per_user_llm(store)
    store.update(
        {
            "telegram.chat_ids": ["777"],
            "users.777.marketplace.name": "ponisha",
            "users.777.credentials.ponisha.method": "auto",
        }
    )

    class Sess:
        submitted = []

        async def open(self):
            return LoginOutcome(
                "need_input",
                inputs=[
                    LoginInput(kind="identifier", label="شماره موبایل", selector="#a"),
                    LoginInput(kind="password", label="رمز عبور", selector="#b"),
                ],
            )

        async def submit(self, values):
            Sess.submitted.append(values)
            return LoginOutcome("ok", cookie_header="sess=abc; csrf=1")

        async def close(self):
            pass

    async def no_provider(*a, **k):
        return None, None

    called = []

    async def fake_post_setup(chat_id, *, site=None, login_wizard=None):
        called.append(chat_id)
        assert site == "ponisha"
        return True

    monkeypatch.setattr("bidpilot.profile_import._provider_for_user", no_provider)
    monkeypatch.setattr(LoginPathManager, "new_session", lambda self, **kw: (Sess(), None))
    monkeypatch.setattr(LoginPathManager, "record", lambda *a, **k: None)
    monkeypatch.setattr(service, "_post_setup", fake_post_setup)

    assert await service._maybe_smart_login("777") is True
    assert "شماره موبایل" in api.last_text
    await service.handle_update(message(777, "09121234567"))
    assert "رمز عبور" in api.last_text
    await service.handle_update(message(777, "s3cret"))

    assert Sess.submitted == [["09121234567", "s3cret"]]
    assert get_user(store, "777", "credentials.ponisha.cookie") == "sess=abc; csrf=1"
    assert get_user(store, "777", "credentials.ponisha.method") == "cookie"
    assert called == ["777"] and "777" not in service._login_wizards
    assert "s3cret" not in repr(store._data if hasattr(store, "_data") else "")


def test_profile_command_keeps_per_user_queue_and_hides_legacy_global_error(tmp_path, monkeypatch):
    import asyncio

    service, api, store = make_service(tmp_path, monkeypatch)
    pending = {"type": "file", "value": str(tmp_path / "private-resume.pdf")}
    store.update(
        {
            "users.777.profile.import_pending": pending,
            # This legacy global value may belong to another account.
            "profile.import_error": "خطای خصوصی کاربر دیگر",
        }
    )

    asyncio.run(service._cmd_profile("777"))

    assert "در صف واردسازی است" in api.last_text
    assert "خطای خصوصی کاربر دیگر" not in api.last_text
    assert "profile:retry" in str(api.sent[-1][2])
    assert store.get("users.777.profile.import_pending") == pending


def test_successful_per_user_import_does_not_delete_legacy_or_other_users_uploads(tmp_path, monkeypatch):
    import asyncio
    import os
    import time

    from bidpilot.profile_import import ImportedProfile

    monkeypatch.chdir(tmp_path)
    service, api, store = make_service(tmp_path, monkeypatch)
    uploads = tmp_path / "data" / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)

    user_pdf = uploads / "tmp_user_777.pdf"
    user_pdf.write_bytes(b"private user's pdf")
    legacy_pdf = uploads / "resume-legacy.pdf"
    legacy_pdf.write_bytes(b"legacy user's pdf")
    another_user_pdf = uploads / "tmp_user_888.pdf"
    another_user_pdf.write_bytes(b"another user's queued pdf")
    old_time = time.time() - 3 * 60 * 60
    os.utime(another_user_pdf, (old_time, old_time))

    store.update(
        {
            "users.777.profile.import_pending": {"type": "file", "value": str(user_pdf)},
            "profile.resume_path": str(legacy_pdf),
        }
    )

    async def ensure_reader(_chat_id):
        return True

    async def fake_run_pending(_store, *, save_dir=None, chat_id=None):
        from bidpilot.profile_import import clear_pending_import

        clear_pending_import(_store, chat_id=chat_id, include_global=False)
        return ImportedProfile(kind="resume", fields={"full_name": "Ali Eghbali"})

    monkeypatch.setattr(service, "_ensure_pdf_reader", ensure_reader)
    monkeypatch.setattr("bidpilot.profile_import.run_pending_import", fake_run_pending)

    asyncio.run(service._import_profile_from_pending("777"))

    assert not user_pdf.exists()
    assert legacy_pdf.exists()
    assert another_user_pdf.exists()
    assert store.get("profile.resume_path") == str(legacy_pdf)
    assert store.get("users.777.profile.resume_path") is None


def test_cleanup_upload_file_cannot_escape_uploads_or_follow_symlinks(tmp_path, monkeypatch):
    service, _, _ = make_service(tmp_path, monkeypatch)
    uploads = service._uploads_dir()
    uploads.mkdir(parents=True, exist_ok=True)

    sibling_dir = uploads.parent / f"{uploads.name}_backup"
    sibling_dir.mkdir(parents=True, exist_ok=True)
    outside = sibling_dir / "private.pdf"
    outside.write_bytes(b"do not delete")

    service._cleanup_upload_file(str(outside))
    assert outside.exists()

    symlink = uploads / "linked.pdf"
    symlink.symlink_to(outside)
    service._cleanup_upload_file(str(symlink))

    assert outside.exists()
    assert not symlink.exists()


async def test_cancel_during_login_wizard_cancels_both_active_states_once(tmp_path, monkeypatch):
    service, api, store = make_service(tmp_path, monkeypatch)
    store.set("telegram.chat_ids", ["777"])
    _seed_per_user_llm(store, "777")
    monkeypatch.setattr("bidpilot.bot.is_onboarding_blocked", lambda *_args: True)
    service._flows["777"] = object()

    class ActiveWizard:
        cancelled = False

        async def cancel(self):
            self.cancelled = True

    wizard = ActiveWizard()
    service._login_wizards["777"] = wizard

    await service.handle_update(message(777, "/cancel"))

    assert wizard.cancelled is True
    assert "777" not in service._login_wizards
    assert "777" not in service._flows
    assert len(api.sent) == 1
    assert "ورود لغو شد" in api.last_text
    assert "گزینه نامعتبر" not in api.last_text


async def test_login_wizard_input_is_redacted_from_incoming_update_logs(tmp_path, monkeypatch):
    service, _api, store = make_service(tmp_path, monkeypatch)
    store.set("telegram.chat_ids", ["777"])
    _seed_per_user_llm(store, "777")
    secret_text = "private-login-identifier-987654"
    logged = []

    class ActiveWizard:
        async def on_text(self, text, message_id):
            assert text == secret_text
            assert message_id == 4242
            return None

    service._login_wizards["777"] = ActiveWizard()
    monkeypatch.setattr(
        service,
        "_log_event",
        lambda level, category, message_text, **fields: logged.append(
            (level, category, message_text, fields)
        ),
    )

    await service.handle_update(message(777, secret_text, 4242))

    update_logs = [item for item in logged if item[1] == "update"]
    assert update_logs
    preview = update_logs[0][3]["preview"]
    assert preview == "<redacted-user-secret>"
    assert update_logs[0][3]["preview_redacted"] is True
    assert secret_text not in repr(logged)



async def test_user_site_request_is_screened_before_admin_queue(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from bidpilot import llm_providers, profile_import, site_registry
    from bidpilot.site_registry import SiteRegistryStore, SiteScreening

    monkeypatch.setenv("BIDPILOT_SITE_REGISTRY_DIR", str(tmp_path / "site-registry"))
    service, api, store = make_service(tmp_path, monkeypatch)
    store.set("telegram.chat_ids", ["777", "7806301378"])
    _seed_per_user_llm(store, "777")

    class FakeLLM:
        async def aclose(self):
            return None

    fake_client = FakeLLM()
    monkeypatch.setattr(
        profile_import,
        "_provider_for_user",
        AsyncMock(return_value=(object(), object())),
    )
    monkeypatch.setattr(llm_providers, "build_client", lambda *_args, **_kwargs: fake_client)
    screening = SiteScreening(
        is_freelance_marketplace=True,
        confidence=0.93,
        summary="کارفرما پروژه منتشر می‌کند و فریلنسر می‌تواند پیشنهاد ارسال کند.",
        evidence=["فهرست پروژه‌های باز", "فرم ارسال پیشنهاد"],
        trust_assessment="غربالگری اولیه؛ بررسی مستقل مدیر لازم است.",
    )
    screen = AsyncMock(return_value=screening)
    monkeypatch.setattr(site_registry, "screen_custom_site", screen)

    await service._begin_site_add("777")
    assert "نام سایت" in api.last_text

    await service._process_site_add_input("777", "بازار نمونه")
    assert "آدرس اصلی سایت" in api.last_text

    await service._process_site_add_input("777", "https://manual-market.example.org")

    screen.assert_awaited_once_with("https://manual-market.example.org", fake_client)
    record = SiteRegistryStore().list()[0]
    assert record["name"] == "بازار نمونه"
    assert record["status"] == "pending_admin"
    assert record["requested_by"] == "777"
    assert "config" not in record
    assert "analysis" not in record

    user_texts = [text for chat, text, _ in api.sent if chat == "777"]
    assert any("در صف بررسی ادمین" in text for text in user_texts)
    # The request notification to an administrator contains a manual-development
    # action, never an AI-generated selector or submission configuration.
    admin_messages = [item for item in api.sent if item[0] == "7806301378"]
    assert admin_messages
    admin_text = " ".join(text for _, text, _ in admin_messages)
    admin_markup = " ".join(str(markup) for _, _, markup in admin_messages)
    assert "درخواست جدید پس از غربالگری AI" in admin_text
    assert f"site-review:dev:{record['site_id']}" in admin_markup
