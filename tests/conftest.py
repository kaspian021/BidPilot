"""Shared test isolation.

The settings store is file-backed (``data/settings.json``) and caches per path.
Without this fixture a test that records a sent proposal writes the daily
counter into the developer's real settings file, and later runs fail with
"daily limit reached". Every test gets its own empty store instead.
"""

from __future__ import annotations

import pytest

from bidpilot import settings_store


@pytest.fixture(autouse=True)
def _isolated_settings_store(tmp_path, monkeypatch):
    monkeypatch.setenv(settings_store.ENV_SETTINGS_PATH, str(tmp_path / "settings.json"))
    settings_store.reset_store_cache()
    yield
    settings_store.reset_store_cache()
