"""Business plan -> technical enforcement (Pro: 30/hour, 3 sites, 60 s gap …)."""

import asyncio
from datetime import datetime, timedelta, timezone

from bidpilot.config import RuntimeConfig
from bidpilot.ratelimit import RateLimiter, UsageGate
from bidpilot.settings_store import SettingsStore
from bidpilot.subscriptions.entitlements import entitlements_for_plan
from bidpilot.subscriptions.plans import get_plan


class _Repo:
    def __init__(self, *, hour=0, day=0, month=0, last=None):
        self._counts = (hour, day, month)
        self._last = last

    async def bids_per_hour(self, user_chat_id=None):
        return self._counts[0]

    async def bids_per_day(self, user_chat_id=None):
        return self._counts[1]

    async def bids_per_month(self, user_chat_id=None):
        return self._counts[2]

    async def oldest_bid_since(self, since, user_chat_id=None):
        return datetime.now(timezone.utc)

    async def last_bid_at(self, user_chat_id=None, source=None):
        return self._last


class _Manager:
    def __init__(self, plan_id):
        self._plan = get_plan(plan_id)

    async def effective_plan(self, chat_id):
        return None, self._plan


def limiter(plan_id: str, repo: _Repo) -> RateLimiter:
    return RateLimiter(
        RuntimeConfig(),
        repo,  # type: ignore[arg-type]
        user_chat_id="42",
        subscription_manager=_Manager(plan_id),
        gate=UsageGate(),
    )


def test_plan_table_matches_the_business_offer():
    pro = get_plan("pro")
    assert (pro.limits.max_bids_per_hour, pro.limits.max_bids_per_day) == (30, 200)
    assert pro.limits.max_active_sites == 3
    assert pro.limits.min_seconds_between_bids == 60
    ent = entitlements_for_plan(pro)
    assert (ent.per_hour, ent.max_sites, ent.max_projects_per_poll) == (30, 3, 60)


async def test_pro_hourly_cap_is_30_not_the_yaml_default():
    assert (await limiter("pro", _Repo(hour=29)).check("parscoders")).allowed
    decision = await limiter("pro", _Repo(hour=30)).check("parscoders")
    assert not decision.allowed and decision.code == "hour" and decision.limit == 30


async def test_free_hourly_cap_is_5():
    decision = await limiter("free", _Repo(hour=5)).check("parscoders")
    assert not decision.allowed and decision.limit == 5


async def test_admin_limit_command_updates_nested_override_and_enforcement_immediately(tmp_path, monkeypatch):
    from bidpilot import settings_store
    from bidpilot.bot import BotService

    store = SettingsStore(tmp_path / "settings.json")
    monkeypatch.setattr(settings_store, "get_store", lambda: store)
    bot = object.__new__(BotService)
    bot.store = store
    bot._log_admin_action = lambda *_args, **_kwargs: None

    class DynamicPlanManager:
        async def effective_plan(self, _chat_id):
            return None, get_plan("free")

    active_limiter = RateLimiter(
        RuntimeConfig(),
        _Repo(day=3),
        user_chat_id="1",
        subscription_manager=DynamicPlanManager(),
        gate=UsageGate(),
    )
    messages = []

    async def send(_chat_id, text, *_args, **_kwargs):
        messages.append(text)

    bot.send = send

    await bot._handle_admin_set("1", "plan:free limits max_bids_per_day 3")

    assert store.get("admin.plans.free.limits.max_bids_per_day") == 3
    assert store.get("admin.plans.free.limits") == {"max_bids_per_day": 3}
    decision = await active_limiter.check("parscoders")
    assert not decision.allowed and decision.code == "day" and decision.limit == 3
    assert "از همین لحظه" in messages[-1]

    await bot._handle_admin_set("1", "plan:free limits max_active_sites 2")
    await bot._handle_admin_set("1", "plan:free limits max_projects_per_poll 7")
    updated = entitlements_for_plan(get_plan("free"))
    assert updated.max_sites == 2
    assert updated.max_projects_per_poll == 7


async def test_admin_cannot_configure_a_zero_site_or_project_cap(tmp_path, monkeypatch):
    from bidpilot import settings_store
    from bidpilot.bot import BotService

    store = SettingsStore(tmp_path / "settings.json")
    monkeypatch.setattr(settings_store, "get_store", lambda: store)
    bot = object.__new__(BotService)
    bot.store = store
    bot._log_admin_action = lambda *_args, **_kwargs: None
    messages = []

    async def send(_chat_id, text, *_args, **_kwargs):
        messages.append(text)

    bot.send = send

    await bot._handle_admin_set("1", "plan:free limits max_active_sites 0")

    assert store.get("admin.plans.free.limits.max_active_sites") is None
    assert "بزرگ‌تر از صفر" in messages[-1]


async def test_admin_plan_assignment_uses_configured_period_and_unknown_plans_are_refused(
    tmp_path, monkeypatch
):
    from sqlalchemy import select

    from bidpilot import settings_store
    from bidpilot.bot import BotService
    from bidpilot.db import Database
    from bidpilot.subscriptions.manager import SubscriptionManager
    from bidpilot.subscriptions.models import UserAccountRow

    database_url = f"sqlite+aiosqlite:///{tmp_path / 'subscriptions.sqlite3'}"
    db = Database(database_url)
    await db.init()
    async with db.session_factory() as session:
        await SubscriptionManager(session).get_or_create_user("42")
        await session.commit()

    store = SettingsStore(tmp_path / "settings.json")
    store.set("database_url", database_url)
    store.set("users.42.plan_id", "elite")
    store.set("admin.plans.pro.period_days", 13)
    monkeypatch.setattr(settings_store, "get_store", lambda: store)
    async with db.session_factory() as session:
        _user, effective = await SubscriptionManager(session).effective_plan("42")
        assert effective.id == "free"

    bot = object.__new__(BotService)
    bot.store = store
    bot._log_admin_action = lambda *_args, **_kwargs: None
    messages = []

    async def send(_chat_id, text, *_args, **_kwargs):
        messages.append(text)

    bot.send = send

    await bot._handle_admin_set("1", "user:42 plan pro")
    async with db.session_factory() as session:
        user = (
            await session.execute(select(UserAccountRow).where(UserAccountRow.telegram_chat_id == "42"))
        ).scalar_one()
        assert user.plan_id == "pro"
        assert user.plan_expires_at is not None
        assert abs((user.plan_expires_at - user.plan_started_at).total_seconds() - 13 * 86400) < 2

    await bot._handle_admin_set("1", "user:42 plan self-made")
    async with db.session_factory() as session:
        user = (
            await session.execute(select(UserAccountRow).where(UserAccountRow.telegram_chat_id == "42"))
        ).scalar_one()
        assert user.plan_id == "pro"
    assert "پلن نامعتبر" in messages[-1]
    await db.dispose()


async def test_gap_is_per_user_across_all_sites():
    """A bid on Ponisha 10 s ago must block Karlancer too (Pro gap = 60 s)."""
    repo = _Repo(last=datetime.now(timezone.utc) - timedelta(seconds=10))
    decision = await limiter("pro", repo).check("karlancer")
    assert not decision.allowed and decision.code == "gap"


async def test_simultaneous_sites_share_the_gap_and_the_caps():
    gate = UsageGate()
    repo = _Repo()
    first = RateLimiter(
        RuntimeConfig(), repo, user_chat_id="7", subscription_manager=_Manager("pro"), gate=gate
    )  # type: ignore[arg-type]
    second = RateLimiter(
        RuntimeConfig(), repo, user_chat_id="7", subscription_manager=_Manager("pro"), gate=gate
    )  # type: ignore[arg-type]

    async with first.slot("parscoders") as decision:
        assert decision.allowed
        other = await second.check("ponisha")
        assert not other.allowed and other.code == "gap"

    await asyncio.sleep(0)  # slot released: the next bid may proceed (no last bid stored)
    assert (await second.check("ponisha")).allowed
