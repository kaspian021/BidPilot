"""Encrypted credential vault + verified session persistence (no passwords)."""

import json
import os
import stat

import pytest

from bidpilot.credentials import (
    mark_credentials_verified,
    save_site_credentials,
    save_verified_site_credentials,
    site_credentials,
)
from bidpilot.settings_store import SettingsStore


def make_store(tmp_path) -> SettingsStore:
    store = SettingsStore(tmp_path / "data" / "settings.json")
    store.set("telegram.chat_ids", ["100", "200"])
    return store


def test_the_session_cookie_is_encrypted_at_rest_but_plain_in_memory(tmp_path):
    store = make_store(tmp_path)
    save_site_credentials(store, "parscoders", method="cookie", cookie="PHPSESSID=top-secret")

    raw = (tmp_path / "data" / "settings.json").read_text(encoding="utf-8")
    assert "PHPSESSID=top-secret" not in raw
    assert "enc:v1:" in raw
    assert (tmp_path / "data" / ".vault.key").exists()

    reopened = SettingsStore(tmp_path / "data" / "settings.json")
    creds = site_credentials("parscoders", reopened)
    assert creds.cookie == "PHPSESSID=top-secret"
    assert creds.cookies["PHPSESSID"] == "top-secret"


def test_a_password_in_an_old_store_is_never_read_or_kept_as_login_material(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {"values": {"credentials": {"ponisha": {"method": "credentials", "password": "old-plain"}}}}
        ),
        encoding="utf-8",
    )
    store = SettingsStore(path)

    creds = site_credentials("ponisha", store)
    assert not hasattr(creds, "password")
    assert creds.ready is False
    assert creds.method == "cookie"


def test_verified_session_is_remembered_and_reused(tmp_path):
    store = make_store(tmp_path)
    save_verified_site_credentials(
        store, "ponisha", chat_id="200", method="cookie", cookie="PHPSESSID=session-200"
    )
    creds = site_credentials("ponisha", store, chat_id="200")
    assert creds.verified_ready is True
    assert creds.verified_method == "cookie"
    assert creds.cookies["PHPSESSID"] == "session-200"
    assert "ورود تأییدشده" in creds.summary
    assert "session-200" not in (tmp_path / "data" / "settings.json").read_text(encoding="utf-8")


def test_a_token_session_is_ready_without_a_cookie(tmp_path):
    store = make_store(tmp_path)
    save_verified_site_credentials(
        store,
        "karlancer",
        chat_id="200",
        method="token",
        token="header.payload.signature",
        token_expires_at=4102444800,
    )
    creds = site_credentials("karlancer", store, chat_id="200")
    assert creds.method == "token"
    assert creds.ready is True
    assert creds.verified_ready is True


def test_changing_the_session_invalidates_the_verification(tmp_path):
    store = make_store(tmp_path)
    save_verified_site_credentials(store, "parscoders", cookie="PHPSESSID=one")
    assert site_credentials("parscoders", store).verified_ready

    save_site_credentials(store, "parscoders", cookie="PHPSESSID=two")
    creds = site_credentials("parscoders", store)
    assert creds.cookie == "PHPSESSID=two"
    assert creds.verified is False and not creds.verified_ready


def test_mark_verified_for_a_per_user_account(tmp_path):
    store = make_store(tmp_path)
    store.update({"users.200.credentials.ponisha.cookie": "PHPSESSID=per-user"})
    assert not site_credentials("ponisha", store, chat_id="200").verified
    mark_credentials_verified(store, "ponisha", chat_id="200", method="cookie")
    creds = site_credentials("ponisha", store, chat_id="200")
    assert creds.verified_ready and creds.verified_at


def test_env_vault_key_wins_and_no_key_file_is_created(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setenv("BIDPILOT_VAULT_KEY", Fernet.generate_key().decode())
    store = make_store(tmp_path)
    save_site_credentials(store, "parscoders", method="cookie", cookie="PHPSESSID=env")

    assert not (tmp_path / "data" / ".vault.key").exists()
    reopened = SettingsStore(tmp_path / "data" / "settings.json")
    assert site_credentials("parscoders", reopened).cookie == "PHPSESSID=env"


def test_wrong_vault_key_fails_loudly_instead_of_using_ciphertext(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet

    from bidpilot.settings_store import SettingsError

    store = make_store(tmp_path)
    save_site_credentials(store, "parscoders", method="cookie", cookie="PHPSESSID=x")

    monkeypatch.setenv("BIDPILOT_VAULT_KEY", Fernet.generate_key().decode())
    with pytest.raises(SettingsError):
        SettingsStore(tmp_path / "data" / "settings.json").get("credentials.parscoders.cookie")


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_vault_key_file_is_private(tmp_path):
    store = make_store(tmp_path)
    save_site_credentials(store, "parscoders", method="cookie", cookie="PHPSESSID=mode")
    key_path = tmp_path / "data" / ".vault.key"
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
