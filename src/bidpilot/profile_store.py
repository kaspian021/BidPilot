"""Each Telegram user's own profile, tools and skills.

The shared ``config/profile.yaml`` and :class:`~bidpilot.config.Profile` defaults
are empty on purpose. A person's role, skills, tools, years, proof line and
price default live only under ``users.<chat_id>.profile.*``.
"""

from __future__ import annotations

import logging
from typing import Any

from .config import Profile
from .per_user import get_user, set_user, user_key
from .settings_store import SettingsStore

log = logging.getLogger(__name__)

#: fields setup writes one by one
PROFILE_FIELDS = (
    "first_name",
    "full_name",
    "role",
    "years_experience",
    "stack",
    "skills",
    "highlights",
    "portfolio_url",
    "signature",
    "tone",
    "fields",
    "intro",
    "proof",
)
_LIST_FIELDS = {"stack", "skills", "highlights", "fields"}
_SHARED_KEYS = (
    "first_name",
    "full_name",
    "role",
    "years_experience",
    "stack",
    "highlights",
    "portfolio_url",
    "signature",
    "tone",
)


def user_profile(store: SettingsStore, chat_id: str | int) -> Profile:
    """Read exactly this user's saved profile; never another person's values."""
    migrate_owner_profile(store)
    values: dict[str, Any] = {}
    for field in PROFILE_FIELDS:
        value = get_user(store, chat_id, f"profile.{field}")
        if value is None:
            continue
        if field in _LIST_FIELDS:
            if isinstance(value, str):
                value = [part.strip() for part in value.replace("،", ",").split(",") if part.strip()]
            values[field] = [str(part) for part in value]
        else:
            values[field] = value
    profile = Profile(**values)
    try:
        default_amount = get_user(store, chat_id, "pricing.default_amount")
        if default_amount is not None:
            profile.default_amount = max(0, int(default_amount))
    except (TypeError, ValueError):
        pass
    return profile


def save_user_profile(store: SettingsStore, chat_id: str | int, **values: Any) -> None:
    """Save one or more profile answers at once, under this user only."""
    payload: dict[str, Any] = {}
    for field, value in values.items():
        if field not in PROFILE_FIELDS:
            continue
        payload[f"profile.{field}"] = value
    for field, value in payload.items():
        set_user(store, chat_id, field, value)


def profile_skills(profile: Profile) -> list[str]:
    """Skills plus the main tools; both are typed by this user."""
    seen: set[str] = set()
    out: list[str] = []
    for value in [*profile.skills, *profile.stack]:
        text = str(value or "").strip()
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            out.append(text)
    return out


def has_skills(profile: Profile) -> bool:
    return bool(profile_skills(profile))


def owner_chat_id(store: SettingsStore) -> str:
    chats = [str(chat) for chat in store.get_list("telegram.chat_ids") if str(chat).strip()]
    return chats[0] if chats else ""


def migrate_owner_profile(store: SettingsStore) -> bool:
    """Copy the old shared profile once into the owner's own user record."""
    owner = owner_chat_id(store)
    if not owner:
        return False
    marker = user_key(owner, "profile.migrated_from_shared")
    if store.get(marker):
        return False
    shared: dict[str, Any] = {}
    for key in _SHARED_KEYS:
        value = store.get(f"profile.{key}")
        if value not in (None, "", []):
            shared[key] = value
    if not shared:
        return False
    if shared.get("stack") and not get_user(store, owner, "profile.skills"):
        shared["skills"] = list(shared["stack"])
    for key, value in shared.items():
        if get_user(store, owner, f"profile.{key}") in (None, "", []):
            set_user(store, owner, f"profile.{key}", value)
    set_user(store, owner, "profile.migrated_from_shared", True)
    log.info("[PROFILE][MIGRATED] shared profile -> users.%s", owner)
    return True


__all__ = [
    "PROFILE_FIELDS",
    "has_skills",
    "migrate_owner_profile",
    "owner_chat_id",
    "profile_skills",
    "save_user_profile",
    "user_profile",
]
