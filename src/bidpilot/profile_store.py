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
    "default_amount",
)
_LIST_FIELDS = {"stack", "skills", "highlights", "fields"}
_SHARED_KEYS = (
    "first_name",
    "full_name",
    "role",
    "years_experience",
    "stack",
    "skills",
    "fields",
    "highlights",
    "intro",
    "proof",
    "portfolio_url",
    "signature",
    "tone",
    "default_amount",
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
        # Older builds stored this under pricing.default_amount; the profile
        # field is canonical now, but keep the per-user legacy key readable.
        default_amount = get_user(store, chat_id, "pricing.default_amount")
        if default_amount is not None and "default_amount" not in values:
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


def migrate_owner_profile(
    store: SettingsStore,
    *,
    legacy_profile: dict[str, Any] | None = None,
    legacy_pricing: dict[str, Any] | None = None,
    legacy_skill_keywords: list[str] | None = None,
) -> bool:
    """Copy a legacy shared profile once into the Telegram owner's user record.

    The former YAML profile and ``profile.*`` settings-store keys were global.
    They are only migration inputs: no normal reader may use them as a profile
    fallback for another user.
    """
    owner = owner_chat_id(store)
    if not owner:
        return False
    marker = user_key(owner, "profile.migrated_from_shared")
    if store.get(marker):
        return False
    shared: dict[str, Any] = {}
    for key in _SHARED_KEYS:
        value = store.get(f"profile.{key}")
        if value in (None, "", []) and legacy_profile is not None:
            value = legacy_profile.get(key)
        if value not in (None, "", []):
            shared[key] = value
    if shared.get("default_amount") in (None, "", 0):
        old_amount = store.get("pricing.default_amount")
        if old_amount in (None, "", 0) and legacy_pricing is not None:
            old_amount = legacy_pricing.get("default_amount")
        if old_amount not in (None, "", 0):
            shared["default_amount"] = old_amount
    if not shared.get("skills") and shared.get("stack"):
        shared["skills"] = list(shared["stack"])
    for key, value in shared.items():
        if get_user(store, owner, f"profile.{key}") in (None, "", []):
            set_user(store, owner, f"profile.{key}", value)
    # Keep the older per-user pricing slot in sync for installations that
    # still read it directly.
    if shared.get("default_amount"):
        if get_user(store, owner, "pricing.default_amount") in (None, "", 0):
            set_user(store, owner, "pricing.default_amount", shared["default_amount"])
    # Skill keywords used to live at the shared top level too. Migrate them
    # independently: an installation may have search keywords but no profile.
    old_keywords = store.get("filters.skill_keywords")
    if old_keywords in (None, "", []):
        old_keywords = legacy_skill_keywords
    if old_keywords and get_user(store, owner, "filters.skill_keywords") in (None, "", []):
        set_user(store, owner, "filters.skill_keywords", list(old_keywords))
    # Remove the retired machine-wide values after copying them. There must be
    # no shared fallback left for later users or future profile reads.
    for key in _SHARED_KEYS:
        store.delete(f"profile.{key}")
    store.delete("pricing.default_amount")
    store.delete("filters.skill_keywords")
    # Mark even an empty migration exactly once. Otherwise a later unrelated
    # shared setting could be silently attributed to the owner on a future read.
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
