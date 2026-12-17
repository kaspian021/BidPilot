"""Rotated session cookies are saved back to the user's own encrypted vault."""

from bidpilot.credentials import (
    merge_refreshed_session_cookies,
    save_verified_site_credentials,
    site_credentials,
)
from bidpilot.settings_store import SettingsStore


def make_store(tmp_path) -> SettingsStore:
    store = SettingsStore(tmp_path / "data" / "settings.json")
    store.set("telegram.chat_ids", ["100", "200"])
    return store


def _connect(store, chat_id, site="newsite", cookie="sid=old; remember=r1"):
    save_verified_site_credentials(store, site, chat_id=chat_id, method="cookie", cookie=cookie)


def test_rotated_value_is_saved_encrypted_for_the_owner_of_the_session(tmp_path):
    store = make_store(tmp_path)
    _connect(store, "200")  # a regular (non-owner) user

    assert merge_refreshed_session_cookies(store, "newsite", {"sid": "new-token"}, chat_id="200")

    creds = site_credentials("newsite", store, chat_id="200")
    assert creds.cookies == {"sid": "new-token", "remember": "r1"}
    assert creds.verified
    raw = (tmp_path / "data" / "settings.json").read_text(encoding="utf-8")
    assert "new-token" not in raw  # still encrypted at rest


def test_only_known_cookies_are_updated_and_nothing_else_is_added(tmp_path):
    store = make_store(tmp_path)
    _connect(store, "200")

    changed = merge_refreshed_session_cookies(
        store, "newsite", {"_ga": "tracker", "csrf": "x", "sid": "old"}, chat_id="200"
    )

    assert changed is False
    assert site_credentials("newsite", store, chat_id="200").cookies == {"sid": "old", "remember": "r1"}


def test_unsafe_cookie_values_are_rejected(tmp_path):
    store = make_store(tmp_path)
    _connect(store, "200")

    assert not merge_refreshed_session_cookies(store, "newsite", {"sid": "a; evil=1"}, chat_id="200")
    assert not merge_refreshed_session_cookies(store, "newsite", {"sid": "a\r\nX: y"}, chat_id="200")
    assert site_credentials("newsite", store, chat_id="200").cookies["sid"] == "old"


def test_unverified_session_is_never_overwritten(tmp_path):
    store = make_store(tmp_path)
    store.set("users.200.credentials.newsite.method", "cookie")
    store.set("users.200.credentials.newsite.cookie", "sid=old")

    assert not merge_refreshed_session_cookies(store, "newsite", {"sid": "anon"}, chat_id="200")
    assert site_credentials("newsite", store, chat_id="200").cookies == {"sid": "old"}


def test_one_users_refresh_never_touches_another_users_session(tmp_path):
    store = make_store(tmp_path)
    _connect(store, "200", cookie="sid=mine")
    store.set("users.300.credentials.newsite.method", "cookie")
    store.set("users.300.credentials.newsite.cookie", "sid=theirs")
    store.set("users.300.credentials.newsite.verified", True)

    merge_refreshed_session_cookies(store, "newsite", {"sid": "mine-2"}, chat_id="200")

    assert site_credentials("newsite", store, chat_id="200").cookies == {"sid": "mine-2"}
    assert site_credentials("newsite", store, chat_id="300").cookies == {"sid": "theirs"}


def test_no_username_or_password_is_ever_written(tmp_path):
    store = make_store(tmp_path)
    _connect(store, "200")

    merge_refreshed_session_cookies(store, "newsite", {"sid": "n"}, chat_id="200")

    creds = site_credentials("newsite", store, chat_id="200")
    assert not hasattr(creds, "password")
    assert not hasattr(creds, "username")


# --------------------------------------------------------------- source hook
import httpx  # noqa: E402
import pytest  # noqa: E402

from bidpilot import settings_store  # noqa: E402
from bidpilot.per_user import user_scope  # noqa: E402
from bidpilot.sources import html_market  # noqa: E402


def _source(store, monkeypatch, *, proven: bool):
    monkeypatch.setattr(settings_store, "get_store", lambda *a, **k: store)
    source = object.__new__(html_market.HtmlMarketSource)
    source.name = "newsite"
    source.settings = {"base_url": "https://newsite.example"}
    source._llm_clients = []
    source._session_proven = proven
    source._owned_client = True
    source._credential_chat_id = "200"
    source.credentials = site_credentials("newsite", store, chat_id="200")
    client = httpx.AsyncClient(base_url="https://newsite.example")
    client.cookies.set("sid", "rotated", domain="newsite.example")
    client.cookies.set("sid", "evil", domain="other.example")
    client.cookies.set("remember", "r2", domain="newsite.example")
    source._client = client
    return source


@pytest.mark.asyncio
async def test_closing_a_proven_source_saves_rotated_first_party_cookies(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    _connect(store, "200")
    source = _source(store, monkeypatch, proven=True)

    with user_scope("200"):
        await source.aclose()

    assert site_credentials("newsite", store, chat_id="200").cookies == {"sid": "rotated", "remember": "r2"}


@pytest.mark.asyncio
async def test_closing_an_unproven_source_saves_nothing(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    _connect(store, "200")
    source = _source(store, monkeypatch, proven=False)

    with user_scope("200"):
        await source.aclose()

    assert site_credentials("newsite", store, chat_id="200").cookies == {"sid": "old", "remember": "r1"}


@pytest.mark.asyncio
async def test_cookie_refresh_uses_the_source_owner_even_after_user_scope_changes(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    _connect(store, "200", cookie="sid=owner-old")
    store.set("users.300.credentials.newsite.method", "cookie")
    store.set("users.300.credentials.newsite.cookie", "sid=other-user")
    store.set("users.300.credentials.newsite.verified", True)

    source = _source(store, monkeypatch, proven=True)
    source._credential_chat_id = "200"

    # Simulate closing a source after its construction/request scope has ended
    # and another user's context has become current.
    with user_scope("300"):
        await source.aclose()

    assert site_credentials("newsite", store, chat_id="200").cookies["sid"] == "rotated"
    assert site_credentials("newsite", store, chat_id="300").cookies["sid"] == "other-user"


def test_expired_session_invalidates_only_the_owner_of_that_source(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    _connect(store, "200", cookie="sid=owner")
    _connect(store, "300", cookie="sid=other")

    monkeypatch.setattr(settings_store, "get_store", lambda *a, **k: store)
    source = object.__new__(html_market.HtmlMarketSource)
    source.name = "newsite"
    source.settings = {"auth": {"mode": "cookie"}}
    source._credential_chat_id = "200"
    source._session_proven = True
    source.credentials = site_credentials("newsite", store, chat_id="200")

    source._invalidate_expired_session()

    assert site_credentials("newsite", store, chat_id="200").verified is False
    assert site_credentials("newsite", store, chat_id="300").verified is True
    assert source.credentials.verified is False
    assert source._session_proven is False
