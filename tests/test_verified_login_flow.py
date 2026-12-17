"""Bot flow: username/password is kept only after a *successful* login test."""

from pathlib import Path

from bidpilot import bot as bot_module
from bidpilot.bot import BotService, Flow
from bidpilot.config import reset_secret_cache
from bidpilot.credentials import save_site_credentials, site_credentials
from bidpilot.per_user import set_user
from bidpilot.settings_store import get_store, reset_store_cache
from bidpilot.sitecheck import SiteCheck

ROOT = Path(__file__).resolve().parents[1]


class FakeAPI:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict | None]] = []

    async def send_message(self, chat_id, text, *, reply_markup=None, parse_mode="HTML"):
        self.sent.append((str(chat_id), text, reply_markup))

    @property
    def texts(self) -> list[str]:
        return [text for _chat, text, _kb in self.sent]


def make_service(tmp_path, monkeypatch):
    monkeypatch.setenv("BIDPILOT_SETTINGS_FILE", str(tmp_path / "data" / "settings.json"))
    reset_store_cache()
    reset_secret_cache()
    store = get_store()
    store.set("telegram.chat_ids", ["777"])
    api = FakeAPI()
    return BotService(store, api, config_path=str(ROOT / "config" / "config.yaml")), api, store


async def test_owner_global_auto_method_starts_the_selected_sites_ai_login(tmp_path, monkeypatch):
    service, _api, store = make_service(tmp_path, monkeypatch)
    store.set("marketplace.name", "ponisha")
    store.set("credentials.ponisha.method", "auto")
    started = []

    async def fake_start(chat_id, site):
        started.append((chat_id, site))

    monkeypatch.setattr(service, "_start_smart_login", fake_start)
    assert await service._maybe_smart_login("777")
    assert started == [("777", "ponisha")]


async def test_post_setup_never_uses_another_sites_global_credentials(tmp_path, monkeypatch):
    service, _api, store = make_service(tmp_path, monkeypatch)
    store.set("marketplace.name", "parscoders")
    save_site_credentials(store, "parscoders", method="cookie", cookie="PHPSESSID=unrelated-site-session")
    calls = []

    async def fake_check(*args, **kwargs):
        calls.append(kwargs)
        return SiteCheck("ponisha", "پونیشا", True, "ok", method="cookie")

    monkeypatch.setattr(bot_module, "check_site", fake_check)
    assert not await service._post_setup("777", site="ponisha")
    assert not calls


async def test_post_setup_verifies_the_exact_selected_site_without_shared_route(tmp_path, monkeypatch):
    service, _api, store = make_service(tmp_path, monkeypatch)
    set_user(store, "777", "credentials.ponisha.cookie", "sid=ponisha-session")
    set_user(store, "777", "credentials.ponisha.method", "cookie")
    calls = []

    async def fake_check(*args, **kwargs):
        calls.append(kwargs)
        return SiteCheck(
            "ponisha",
            "پونیشا",
            True,
            "ورود تأیید شد",
            method="cookie",
            session_ok=True,
            web_session_state="logged_in",
        )

    monkeypatch.setattr(bot_module, "check_site", fake_check)
    # The live DOM detector is available for this registered site; only the
    # adapter's per-user session check decides whether the account is ready.
    assert await service._post_setup("777", site="ponisha")
    assert calls and calls[0]["site"] == "ponisha"


def test_market_login_selector_does_not_ask_for_a_universal_login_method(tmp_path, monkeypatch):
    from bidpilot.onboarding import marketplace_login_site_questions

    _service, _api, store = make_service(tmp_path, monkeypatch)
    questions = marketplace_login_site_questions(store, "777")
    assert len(questions) == 1
    assert questions[0].key == "marketplace.login_site"
    assert "کدام سایت" in questions[0].prompt
    assert "روش ورود به سایت چطور" not in questions[0].prompt


async def test_a_successful_session_test_marks_the_browser_session_verified(tmp_path, monkeypatch):
    service, _api, store = make_service(tmp_path, monkeypatch)
    store.set("marketplace.name", "parscoders")
    save_site_credentials(store, "parscoders", method="cookie", cookie="PHPSESSID=from-browser")

    async def fake_check(*args, **kwargs):
        return SiteCheck(
            "parscoders",
            "پارس‌کدرز",
            True,
            "وارد حساب کاربری شدیم ✅",
            method="cookie",
            projects=3,
            session_ok=True,
        )

    monkeypatch.setattr(bot_module, "check_site", fake_check)
    await service._post_setup("777")

    creds = site_credentials("parscoders", store)
    assert creds.verified_ready is True
    assert creds.cookies["PHPSESSID"] == "from-browser"
    raw = (tmp_path / "data" / "settings.json").read_text(encoding="utf-8")
    assert "from-browser" not in raw


async def test_a_failed_session_test_is_not_marked_verified(tmp_path, monkeypatch):
    service, _api, store = make_service(tmp_path, monkeypatch)
    store.set("marketplace.name", "parscoders")
    save_site_credentials(store, "parscoders", method="cookie", cookie="PHPSESSID=stale")

    async def fake_check(*args, **kwargs):
        return SiteCheck("parscoders", "پارس‌کدرز", False, "نشست منقضی است.", method="cookie")

    monkeypatch.setattr(bot_module, "check_site", fake_check)
    await service._post_setup("777")

    creds = site_credentials("parscoders", store)
    assert creds.verified is False
    assert creds.verified_ready is False


async def test_step3_onboarding_finish_starts_selected_site_login_wizard(tmp_path, monkeypatch):
    """Initial onboarding uses the same per-site login discovery as /market."""
    service, _api, store = make_service(tmp_path, monkeypatch)
    set_user(store, "777", "marketplace.login_site", "ponisha")
    started = []

    async def fake_start(chat_id, site):
        started.append((chat_id, site))

    monkeypatch.setattr(service, "_start_smart_login", fake_start)
    await service._finish_flow("777", Flow(name="user_market_style_pricing"))

    assert started == [("777", "ponisha")]


async def test_saved_cookie_is_not_preflighted_before_the_shared_login_route_is_ready(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from bidpilot import credentials as credentials_module
    from bidpilot.sitepath import login_manager as login_manager_module

    service, api, store = make_service(tmp_path, monkeypatch)
    monkeypatch.setattr(
        credentials_module,
        "site_credentials",
        lambda *_args, **_kwargs: SimpleNamespace(verified_ready=True),
    )

    class Manager:
        def is_available(self, site):
            assert site == "parscoders"
            return False

        def state(self, site):
            assert site == "parscoders"
            return {"login_state": "unlearned"}

    monkeypatch.setattr(login_manager_module, "get_login_manager", lambda: Manager())

    async def entitlements(_chat_id):
        return SimpleNamespace(max_sites=3)

    async def preflight(*_args, **_kwargs):
        raise AssertionError("session preflight must wait until the route is ready")

    started = []

    async def start_login(chat_id, site):
        started.append((chat_id, site))

    monkeypatch.setattr(service, "_entitlements", entitlements)
    monkeypatch.setattr(service, "_post_setup", preflight)
    monkeypatch.setattr(service, "_start_smart_login", start_login)

    assert await service._connect_marketplace_site("777", "parscoders")
    assert started == [("777", "parscoders")]
    assert not any("ورود به حساب انجام نشد" in text for text in api.texts)


async def test_manual_only_marketplace_rechecks_live_login_before_cookie_fallback(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from bidpilot import credentials as credentials_module
    from bidpilot.per_user import get_user
    from bidpilot.sitepath import login_manager as login_manager_module

    service, api, store = make_service(tmp_path, monkeypatch)
    monkeypatch.setattr(
        credentials_module,
        "site_credentials",
        lambda *_args, **_kwargs: SimpleNamespace(verified_ready=False),
    )

    class Manager:
        def state(self, site):
            assert site == "ponisha"
            return {"login_state": "manual_only"}

    monkeypatch.setattr(login_manager_module, "get_login_manager", lambda: Manager())

    async def entitlements(_chat_id):
        return SimpleNamespace(max_sites=3)

    started = []

    async def start_login(chat_id, site):
        started.append((chat_id, site))

    monkeypatch.setattr(service, "_entitlements", entitlements)
    monkeypatch.setattr(service, "_start_smart_login", start_login)

    assert await service._connect_marketplace_site("777", "ponisha")
    assert started == [("777", "ponisha")]
    assert get_user(store, "777", "credentials.ponisha.method") is None
    assert not any("کوکی نشست" in text for text in api.texts)


async def test_adaptive_login_does_not_persist_a_shared_method_route(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from bidpilot import credentials as credentials_module
    from bidpilot.sitepath.login_catalog import LoginMethodCatalog, LoginMethodSummary
    from bidpilot.sitepath.login_manager import LoginPathManager
    from bidpilot.sitepath.login_schema import (
        LoginInput,
        LoginMethodOption,
        LoginPath,
        LoginPhase,
        parse_login_path,
    )
    from bidpilot.sitepath.store import PlaybookStore

    service, _api, _store = make_service(tmp_path, monkeypatch)
    manager = LoginPathManager(
        PlaybookStore(tmp_path / "sitepaths", suffix=".login", parser=parse_login_path)
    )
    manager.save_catalog(
        "ponisha",
        LoginMethodCatalog(
            site="ponisha",
            login_path="/users/login",
            methods=[LoginMethodSummary(id="password", label="ورود با رمز")],
            recommended_method_id="password",
        ),
    )
    phase = LoginPhase(
        inputs=[LoginInput(kind="identifier", label="ایمیل", selector="#email")],
        submit_selector="#submit",
    )
    option = LoginMethodOption(id="password", label="ورود با رمز", phases=[phase])
    path = LoginPath(
        site="ponisha",
        login_path="/users/login",
        phases=[phase],
        methods=[option],
        active_method_id="password",
    )
    assert manager.claim_method_learning("ponisha", "password", owner_id="777")
    session = SimpleNamespace(
        catalog_mode=True,
        selected_method_id="password",
        selected_version=None,
        learned_live=True,
        path=path,
    )
    wizard = SimpleNamespace(session=session, method_lease_claimed=True)

    monkeypatch.setattr(
        credentials_module,
        "site_credentials",
        lambda *_args, **_kwargs: SimpleNamespace(ready=True),
    )
    from bidpilot.sitepath import login_manager as login_manager_module

    monkeypatch.setattr(login_manager_module, "get_login_manager", lambda: manager)

    async def confirmed_check(*_args, **_kwargs):
        return SiteCheck(
            "ponisha",
            "پونیشا",
            True,
            "نشست تأیید شد",
            method="cookie",
            session_ok=True,
            web_session_state="logged_in",
        )

    monkeypatch.setattr(bot_module, "check_site", confirmed_check)
    assert await service._post_setup("777", site="ponisha", login_wizard=wizard)
    assert manager.stored_method("ponisha", "password") is None
    assert manager.method_state("ponisha", "password") == "unlearned"
    assert wizard.method_lease_claimed is False


async def test_failed_adapter_check_never_persists_a_route_or_keeps_a_lease(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from bidpilot import credentials as credentials_module
    from bidpilot.sitepath.login_catalog import LoginMethodCatalog, LoginMethodSummary
    from bidpilot.sitepath.login_manager import LoginPathManager
    from bidpilot.sitepath.login_schema import (
        LoginInput,
        LoginMethodOption,
        LoginPath,
        LoginPhase,
        parse_login_path,
    )
    from bidpilot.sitepath.store import PlaybookStore

    service, _api, _store = make_service(tmp_path, monkeypatch)
    manager = LoginPathManager(
        PlaybookStore(tmp_path / "sitepaths", suffix=".login", parser=parse_login_path)
    )
    manager.save_catalog(
        "ponisha",
        LoginMethodCatalog(
            site="ponisha",
            login_path="/users/login",
            methods=[LoginMethodSummary(id="password", label="ورود با رمز")],
            recommended_method_id="password",
        ),
    )
    phase = LoginPhase(
        inputs=[LoginInput(kind="identifier", label="ایمیل", selector="#email")],
        submit_selector="#submit",
    )
    option = LoginMethodOption(id="password", label="ورود با رمز", phases=[phase])
    path = LoginPath(
        site="ponisha",
        login_path="/users/login",
        phases=[phase],
        methods=[option],
        active_method_id="password",
    )
    assert manager.claim_method_learning("ponisha", "password", owner_id="777")
    session = SimpleNamespace(
        catalog_mode=True,
        selected_method_id="password",
        selected_version=None,
        learned_live=True,
        path=path,
    )
    wizard = SimpleNamespace(session=session, method_lease_claimed=True)

    monkeypatch.setattr(
        credentials_module,
        "site_credentials",
        lambda *_args, **_kwargs: SimpleNamespace(ready=True),
    )
    from bidpilot.sitepath import login_manager as login_manager_module

    monkeypatch.setattr(login_manager_module, "get_login_manager", lambda: manager)

    async def failed_check(*_args, **_kwargs):
        return SiteCheck("ponisha", "پونیشا", False, "نشست معتبر نیست", method="cookie")

    monkeypatch.setattr(bot_module, "check_site", failed_check)
    assert not await service._post_setup("777", site="ponisha", login_wizard=wizard)
    assert manager.stored_method("ponisha", "password") is None
    assert manager.method_state("ponisha", "password") == "unlearned"
    assert wizard.method_lease_claimed is False
