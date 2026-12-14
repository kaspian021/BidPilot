"""Typed configuration.

Priority (highest first):
  1. ``data/settings.json`` — everything the user answered in ``bidpilot setup`` or
     in the Telegram bot. No ``.env`` file is needed.
  2. environment variables / ``.env`` — optional legacy fallback (Docker, CI).
  3. ``config/config.yaml`` + ``config/profile.yaml`` — committed defaults.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

import yaml
from pydantic import AliasChoices, BaseModel, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .llm_providers import DEFAULT_FALLBACKS, DEFAULT_PROVIDER, get_preset
from .settings_store import SettingsStore, get_store

log = logging.getLogger(__name__)


class Profile(BaseModel):
    """Who the bid speaks for. Everything the LLM is allowed to claim lives here."""

    first_name: str = ""
    full_name: str = ""
    role: str = ""
    years_experience: int = 0
    #: main tools this user typed; empty until the user registers them
    stack: list[str] = Field(default_factory=list)
    #: skills this user typed; separate from tools on purpose
    skills: list[str] = Field(default_factory=list)
    #: work areas (app, web, bot, …) chosen by this user
    fields: list[str] = Field(default_factory=list)
    #: one-line self introduction written by this user
    intro: str = ""
    #: one honest line about real work; optional
    proof: str = ""
    highlights: list[str] = Field(default_factory=list)
    signature: str = ""
    portfolio_url: str = ""
    #: this user's fallback price when a project states no budget; 0 = unset
    default_amount: int = 0
    tone: str = ""
    forbidden_claims: list[str] = Field(
        default_factory=lambda: ["تضمین رتبه یک گوگل", "پشتیبانی ۲۴ ساعته رایگان", "تخفیف ویژه"]
    )

    PLACEHOLDERS: ClassVar[tuple[str, ...]] = (
        "نام شما",
        "نام و نام خانوادگی شما",
        "change me",
        "your name",
        "programmer",
    )

    @property
    def skills_all(self) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for value in [*self.skills, *self.stack]:
            text = str(value or "").strip()
            if text and text.casefold() not in seen:
                seen.add(text.casefold())
                out.append(text)
        return out

    def problems(self) -> list[str]:
        """Human-readable list of things that must be fixed before going live."""
        issues: list[str] = []
        for field in ("first_name", "full_name", "role"):
            value = (getattr(self, field) or "").strip()
            if not value or any(pl in value.lower() for pl in self.PLACEHOLDERS):
                issues.append(f"{field} در پروفایل پر نشده است (از تنظیمات پروفایل پر کن).")
        if not self.skills_all:
            issues.append("مهارتی ثبت نشده؛ از تنظیمات پروفایل مهارت‌هایت را بنویس.")
        if self.years_experience < 0:
            issues.append("years_experience نمی‌تواند منفی باشد.")
        return issues

    @property
    def stack_short(self) -> str:
        return "، ".join(self.stack[:4])

    @property
    def skills_all_short(self) -> str:
        return "، ".join(self.skills_all[:4])

    def intro_line(self) -> str:
        if not (self.first_name or self.role or self.stack or self.skills):
            return ""
        years = f"{self.years_experience} سال تجربه" if self.years_experience else ""
        skills = "، ".join(self.skills[:4])
        parts = [part for part in (self.role, years, self.stack_short, skills) if part]
        identity = self.first_name or self.role or ""
        return f"من {identity} هستم، {'، '.join(parts)}." if identity else "، ".join(parts) + "."


class RuntimeConfig(BaseModel):
    submit_mode: str = "dry_run"  # "live" = actually POST the bid
    poll_interval_seconds: int = 120
    jitter_seconds: int = 30
    max_bids_per_hour: int = 10
    max_bids_per_day: int = 60
    min_seconds_between_bids: int = 90
    max_projects_per_poll: int = 30
    notify_on_skip: bool = True
    #: one grouped message per cycle instead of one message per project
    notify_digest: bool = True
    notify_error_cooldown_seconds: int = 1_800
    #: when a marketplace answers with a "JavaScript required" interstitial,
    #: pause *that source* this long (doubling on repeats) instead of killing
    #: the whole daemon or hammering the site every poll interval
    javascript_cooldown_seconds: int = 1_800
    request_timeout_seconds: float = 25.0
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )

    @property
    def live(self) -> bool:
        return self.submit_mode.strip().lower() == "live"


class FiltersConfig(BaseModel):
    include_keywords: list[str] = Field(default_factory=list)
    exclude_keywords: list[str] = Field(default_factory=list)
    min_budget: int | None = None
    max_budget: int | None = None
    categories_allow: list[str] = Field(default_factory=list)
    skip_negotiable: bool = False
    #: bid only on projects that state a budget (no guessing at a fair price)
    require_budget: bool = True
    #: bid only when the project mentions something the user can actually do
    require_skill_match: bool = True
    #: extra skill words; empty = derived from the user's profile (stack + role)
    skill_keywords: list[str] = Field(default_factory=list)


#: greeting + price/delivery sentence + signature do not fit below this
PROPOSAL_MIN_MAX_CHARS = 900


class ProposalConfig(BaseModel):
    """What the bid should *sound* like — set by the user, not by the developer."""

    language: str = "fa"
    min_chars: int = 320
    max_chars: int = 1_500
    max_emoji: int = 2
    greeting: str = "سلام و وقت بخیر"
    #: free-text description of the voice the user wants (e.g. "خودمانی و گرم").
    #: When empty, ``profile.tone`` is used.
    tone: str = ""
    #: the user's own rules for how to pitch, e.g. "همیشه اول یک سؤال بپرس و
    #: روی تحویل مرحله‌ای تأکید کن؛ از تعریف از کارفرما استفاده نکن."
    style_instructions: str = ""
    on_generation_failure: str = "skip"  # "skip" | "template"
    banned_phrases: list[str] = Field(
        default_factory=lambda: ["تضمین رتبه", "ارزان‌ترین قیمت", "۱۰۰٪ تضمینی", "بهترین در ایران"]
    )


class TelegramConfig(BaseModel):
    enabled: bool = True
    chat_ids: list[str] = Field(default_factory=list)
    send_full_proposal: bool = True


class LLMConfig(BaseModel):
    """OpenAI-compatible model settings.

    The default is **Groq** because it offers a free tier with a permanent token
    (see :mod:`bidpilot.llm_providers` for the full list of free presets).
    ``base_url`` / ``model`` are filled from the preset when left empty.
    """

    enabled: bool = True
    provider: str = DEFAULT_PROVIDER
    base_url: str = ""
    model: str = ""
    #: tried in order when the primary provider is unavailable or rate-limited
    fallbacks: list[str] = Field(default_factory=lambda: list(DEFAULT_FALLBACKS))
    temperature: float = 0.6
    max_tokens: int = 1_600
    timeout_seconds: float = 45.0
    #: tokens per minute to stay under (0 = take the provider preset's value).
    #: Free Groq keys allow 8,000/min; the client waits instead of getting 429s.
    tokens_per_minute: int = 0
    #: simultaneous model calls per user (several marketplaces run at once on one key)
    max_concurrency: int = 2
    #: forward LLM traffic through a local proxy (e.g. V2Ray on 127.0.0.1:10809).
    #: Groq answers HTTP 403 to Iranian IPs, so this is often the only way in.
    proxy: str = ""
    #: reasoning models (gpt-oss, qwen3…) spend output tokens thinking; "low"
    #: keeps that cheap. Empty = keep the provider default.
    reasoning_effort: str = ""
    extra_headers: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _fill_from_preset(self) -> LLMConfig:
        try:
            preset = get_preset(self.provider)
        except KeyError:
            return self
        if not self.base_url.strip():
            self.base_url = preset.base_url
        if not self.model.strip():
            self.model = preset.model
        return self

    @property
    def provider_title(self) -> str:
        try:
            return get_preset(self.provider).title
        except KeyError:
            return self.provider


class SourceConfig(BaseModel):
    type: str
    enabled: bool = True
    settings: dict[str, Any] = Field(default_factory=dict)


class AppConfig(BaseModel):
    log_level: str = "INFO"
    database_url: str = "sqlite+aiosqlite:///data/bidpilot.sqlite3"
    data_dir: str = "data"
    profile: Profile = Field(default_factory=Profile)
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    pricing: dict[str, Any] = Field(default_factory=dict)
    filters: FiltersConfig = Field(default_factory=FiltersConfig)
    proposal: ProposalConfig = Field(default_factory=ProposalConfig)
    notifications: TelegramConfig = Field(default_factory=TelegramConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    sources: list[SourceConfig] = Field(default_factory=list)
    #: job boards are separate from marketplaces: they are read, never bid
    jobs: list[SourceConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _sane_proposal_limits(self) -> AppConfig:
        """A proposal that cannot hold its own price is not a proposal.

        The greeting + price + delivery sentence + signature already need ~450
        characters, so a smaller ``max_chars`` is raised to the floor instead of
        failing every bid at validation time.
        """
        proposal = self.proposal
        if proposal.max_chars < PROPOSAL_MIN_MAX_CHARS:
            proposal.max_chars = PROPOSAL_MIN_MAX_CHARS
        ceiling = max(proposal.max_chars - 100, 120)
        if proposal.min_chars < 120 or proposal.min_chars > ceiling:
            proposal.min_chars = min(max(proposal.min_chars, 300), ceiling)
        return self

    def source(self, type_name: str) -> SourceConfig | None:
        for src in self.sources:
            if src.type == type_name:
                return src
        return None

    def job_source(self, type_name: str) -> SourceConfig | None:
        """One job board entry from the ``jobs`` section (disabled boards included)."""
        for entry in self.jobs:
            if entry.type == type_name:
                return entry
        return None


class Secrets(BaseSettings):
    """Everything sensitive.

    Values come from environment / ``.env`` (optional) and are then overridden by
    the persisted settings store — i.e. whatever the user typed in the wizard or
    in the Telegram bot. Nothing here has to be provided via ``.env``.
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    telegram_bot_token: str | None = None
    telegram_chat_ids: str | None = None  # comma separated: "12345,-100987654"
    llm_api_key: str | None = None
    #: provider id -> permanent key (Groq, Gemini, OpenRouter, …)
    llm_keys: dict[str, str] = Field(default_factory=dict)
    # NOTE: .env.example historically documented "PARSOCODERS_COOKIE"
    # (an extra "O"); the field is "parscoders_*". Both spellings are accepted
    # so an old .env, a typo or the docs never silently drop the credentials.
    parscoders_cookie: str | None = Field(
        default=None,
        validation_alias=AliasChoices("PARSOCODERS_COOKIE", "PARSCODERS_COOKIE"),
    )
    database_url: str | None = None

    def chat_ids_list(self) -> list[str]:
        raw = self.telegram_chat_ids or ""
        return [c.strip() for c in raw.replace(";", ",").split(",") if c.strip()]


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_yaml(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        return {}
    with p.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


#: Store sections whose values are plain (non-secret) configuration.
STORE_CONFIG_SECTIONS: dict[str, tuple[str, ...]] = {
    "proposal": (
        "language",
        "tone",
        "style_instructions",
        "greeting",
        "min_chars",
        "max_chars",
        "max_emoji",
    ),
    "llm": (
        "provider",
        "base_url",
        "model",
        "fallbacks",
        "proxy",
        "reasoning_effort",
        "tokens_per_minute",
        "max_tokens",
    ),
    "filters": (
        "include_keywords",
        "exclude_keywords",
        "min_budget",
        "max_budget",
        "require_budget",
        "require_skill_match",
    ),
    "runtime": (
        "submit_mode",
        "poll_interval_seconds",
        "max_bids_per_hour",
        "max_bids_per_day",
        "notify_digest",
        "notify_on_skip",
    ),
}


def _stored_section(store: SettingsStore, section: str) -> dict[str, Any]:
    stored: dict[str, Any] = {}
    for field in STORE_CONFIG_SECTIONS.get(section, ()):
        value = store.get(f"{section}.{field}")
        if value is not None and value != "":
            stored[field] = value
    return stored


def apply_store_to_raw(raw: dict[str, Any], store: SettingsStore) -> dict[str, Any]:
    """Overlay shared application settings, never a person's profile."""
    raw = dict(raw or {})
    for section in ("proposal", "llm", "runtime", "filters"):
        stored = _stored_section(store, section)
        if stored:
            raw[section] = deep_merge(raw.get(section) or {}, stored)

    chat_ids = store.get("telegram.chat_ids")
    if chat_ids:
        notifications = dict(raw.get("notifications") or {})
        notifications["chat_ids"] = chat_ids
        raw["notifications"] = notifications

    ratio = store.get("pricing.ratio")
    if ratio is not None:
        try:
            value = min(1.0, max(0.0, float(ratio)))
        except (TypeError, ValueError):
            value = None
        if value is not None:
            pricing = dict(raw.get("pricing") or {})
            pricing["ratio"] = value
            raw["pricing"] = pricing

    marketplace = store.get("marketplace.name")
    if marketplace:
        sources = [dict(src) for src in (raw.get("sources") or [])]
        found = False
        for source in sources:
            source["enabled"] = source.get("type") == marketplace
            if source.get("type") == marketplace:
                found = True
        if not found:
            sources.insert(0, {"type": str(marketplace), "enabled": True, "settings": {}})
        base_url = store.get("marketplace.base_url")
        if base_url:
            for source in sources:
                if source.get("type") == marketplace:
                    source["settings"] = {**(source.get("settings") or {}), "base_url": base_url}
        raw["sources"] = sources

    return raw


def secrets_from_store(base: Secrets, store: SettingsStore) -> Secrets:
    """Return a copy of ``base`` with every stored credential applied (store wins)."""
    updates: dict[str, Any] = {}

    token = store.get("telegram.bot_token")
    if token:
        updates["telegram_bot_token"] = token
    chat_ids = store.get("telegram.chat_ids")
    if chat_ids:
        updates["telegram_chat_ids"] = ",".join(str(c) for c in chat_ids)

    keys = {str(k): str(v) for k, v in (store.get("llm.keys") or {}).items() if v}
    api_key = store.get("llm.api_key")
    provider = str(store.get("llm.provider") or DEFAULT_PROVIDER).strip().lower()
    if api_key:
        keys[str(provider)] = str(api_key)
    if keys:
        updates["llm_keys"] = {**base.llm_keys, **keys}
        primary = keys.get(str(provider)) or api_key
        if primary:
            updates["llm_api_key"] = primary
    elif api_key:
        updates["llm_api_key"] = api_key

    for field in ("cookie",):
        value = store.get(f"credentials.parscoders.{field}")
        if value:
            updates[f"parscoders_{field}"] = value

    return base.model_copy(update=updates) if updates else base


def load_config(
    config_path: str | Path = "config/config.yaml",
    *,
    store: SettingsStore | None = None,
) -> AppConfig:
    """Load YAML defaults, local overrides and finally the persisted user settings."""
    store = store or get_store()
    raw = load_yaml(config_path)
    local_path = Path(config_path).with_name("config.local.yaml")
    if local_path.exists():
        raw = deep_merge(raw, load_yaml(local_path))

    profile_path = Path(raw.get("profile_path") or Path(config_path).parent / "profile.yaml")
    legacy_profile: dict[str, Any] = {}
    if profile_path.exists():
        legacy_profile = deep_merge(load_yaml(profile_path), raw.get("profile", {}) or {})
    else:
        legacy_profile = dict(raw.get("profile") or {})

    # Old versions placed personal values in profile.yaml or profile.* in the
    # shared settings store. Migrate those values once to the configured owner;
    # after that, shared AppConfig instances retain only generic policy fields.
    from .profile_store import migrate_owner_profile

    legacy_filters = dict(raw.get("filters") or {})
    migrate_owner_profile(
        store,
        legacy_profile=legacy_profile,
        legacy_pricing=dict(raw.get("pricing") or {}),
        legacy_skill_keywords=legacy_filters.get("skill_keywords") or [],
    )
    raw["profile"] = {
        key: value for key, value in legacy_profile.items() if key == "forbidden_claims"
    }
    # A user-entered skill override is no more shared than the profile itself.
    if "skill_keywords" in legacy_filters:
        legacy_filters["skill_keywords"] = []
        raw["filters"] = legacy_filters

    raw = apply_store_to_raw(raw, store)
    cfg = AppConfig(**raw)

    # Derive secrets from *this* store (plus env/.env), not from the process cache,
    # so an explicit store cannot be contaminated by an earlier caller.
    secrets = secrets_from_store(Secrets(), store)
    if secrets.database_url:
        cfg.database_url = secrets.database_url
    chat_ids = secrets.chat_ids_list()
    if chat_ids:
        cfg.notifications.chat_ids = chat_ids
    return cfg


@lru_cache(maxsize=1)
def get_secrets() -> Secrets:
    """Environment / .env values, overridden by the persisted settings store."""
    base = Secrets()
    try:
        stored = secrets_from_store(base, get_store())
    except Exception as exc:  # a broken settings file must not brick the app
        log.warning("Could not read %s: %s", get_store().path, exc)
        stored = base
    return stored


def load_profile(path: str | Path) -> Profile:
    return Profile(**load_yaml(path))


def reset_secret_cache() -> None:
    """Test helper."""
    get_secrets.cache_clear()
