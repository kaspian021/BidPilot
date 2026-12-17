"""Telegram control bot — the whole configuration lives in the chat.

What the user can do here (no ``.env``, no file editing):

``/start``    connect, then guided setup if something is missing
``/setup``    walk through every question again (existing answers are defaults)
``/style``    choose the tone + write free-form instructions for how to pitch
``/profile``  name, experience, stack, portfolio, signature
``/llm``      pick a free AI provider and paste its permanent key
``/market``   choose the marketplace and sign in to it in a real browser window
``/status``   what is configured, masked secrets, readiness
``/preview``  generate a real proposal for a real project, without sending
``/mode``     switch between dry-run and live
``/test``     verify the AI key and the Telegram connection
``/help``     this list

The bot is intentionally thin: all state lives in
:class:`bidpilot.settings_store.SettingsStore` and all questions come from
:mod:`bidpilot.onboarding`, so the CLI wizard and the bot always stay in sync.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Any

import httpx

from . import llm_help
from .automation import Automation
from .llm_providers import LLMProvider, get_preset, verify_provider
from .notifications.telegram import split_message
from .onboarding import (
    STAGE_TITLES,
    Question,
    QuestionError,
    all_questions,
    apply_answer,
    bid_percent,
    invalidate_preview_proof,
    mark_preview_ok,
    mark_setup_complete,
    missing_steps,
    mode_questions,
    parse_answer,
    preview_is_fresh,
    pricing_questions,
    readiness,
    save_chat_id,
    site_label,
    sites_overview,
    status_text,
    style_questions,
    tone_summary,
    user_llm_questions,
    user_pricing_questions,
)
from .per_user import (
    get_user,
    get_user_llm_api_key,
    get_user_llm_model,
    get_user_llm_provider_id,
    is_llm_onboarding_done,
    is_marketplace_onboarding_done,
    is_onboarding_blocked,
    is_profile_onboarding_done,
    onboarding_progress,
    set_user,
    set_user_llm_verified,
)
from .settings_store import SettingsStore, get_store
from .sitecheck import check_site
from .telegram_ux import TelegramUX, help_menu, help_section, job_keyboard, user_error

# Admin helpers alias - bot.py historically used esc/hr as short names
esc = escape


def hr() -> str:
    return "───────────────"


log = logging.getLogger(__name__)


class BotAPIError(RuntimeError):
    """A failed Bot API call. ``retry_after`` is set for HTTP 429 (flood control)."""

    def __init__(self, message: str = "", *, status: int = 0, retry_after: float = 0.0) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class TelegramAPI:
    """Thin Bot API client (no SDK)."""

    def __init__(
        self,
        token: str,
        *,
        client: httpx.AsyncClient | None = None,
        base_url: str = "https://api.telegram.org",
        timeout: float = 70.0,
        proxy: str = "",
    ) -> None:
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        #: api.telegram.org is blocked in Iran — a local proxy is the only way in
        self.proxy = (proxy or "").strip()
        self._client = client

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            kwargs: dict[str, Any] = {"timeout": self.timeout}
            if self.proxy:
                kwargs["proxy"] = self.proxy
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    async def set_proxy(self, proxy: str) -> None:
        """Switch the proxy without restarting the bot (closes the old client)."""
        self.proxy = (proxy or "").strip()
        await self.aclose()

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _scrub(self, message: str) -> str:
        """The token is part of the request URL — never let it reach a log."""
        return message.replace(self.token, "***") if self.token else message

    #: how many times a flood-controlled (429) or 5xx call is retried before giving up
    MAX_RETRIES = 2
    #: never sleep longer than this for one ``retry_after`` (a stuck bot is worse)
    MAX_RETRY_SLEEP = 30.0

    async def call(self, method: str, **params: Any) -> Any:
        attempt = 0
        while True:
            try:
                return await self._call_once(method, **params)
            except BotAPIError as exc:
                transient = exc.status == 429 or 500 <= exc.status < 600
                if not transient or attempt >= self.MAX_RETRIES:
                    raise
                delay = min(exc.retry_after or (1.0 + attempt), self.MAX_RETRY_SLEEP)
                attempt += 1
                log.warning(
                    "Telegram %s answered HTTP %s; retry %s/%s in %.1fs",
                    method,
                    exc.status,
                    attempt,
                    self.MAX_RETRIES,
                    delay,
                )
                await asyncio.sleep(delay)

    async def _call_once(self, method: str, **params: Any) -> Any:
        client = await self._get_client()
        try:
            response = await client.post(f"{self.base_url}/bot{self.token}/{method}", json=params)
        except httpx.HTTPError as exc:  # pragma: no cover - network
            raise BotAPIError(self._scrub(f"اتصال به تلگرام برقرار نشد: {exc}")) from exc
        try:
            payload = response.json()
        except ValueError as exc:  # pragma: no cover
            raise BotAPIError(
                f"پاسخ نامعتبر تلگرام (HTTP {response.status_code})", status=response.status_code
            ) from exc
        if response.status_code >= 400 or not payload.get("ok", False):
            description = payload.get("description") or f"HTTP {response.status_code}"
            retry_after = 0.0
            try:
                retry_after = float((payload.get("parameters") or {}).get("retry_after") or 0)
            except (TypeError, ValueError):
                retry_after = 0.0
            raise BotAPIError(str(description), status=response.status_code, retry_after=retry_after)
        return payload.get("result")

    # ------------------------------------------------------------- helpers
    async def get_me(self) -> dict[str, Any]:
        return await self.call("getMe") or {}

    async def get_updates(self, offset: int | None = None, timeout: int = 50) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message", "edited_message", "callback_query"],
        }
        if offset is not None:
            params["offset"] = offset
        return await self.call("getUpdates", **params) or []

    async def send_message(
        self,
        chat_id: str | int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str = "HTML",
    ) -> None:
        for chunk in split_message(text, 3_800):
            params: dict[str, Any] = {
                "chat_id": str(chat_id),
                "text": chunk,
                "disable_web_page_preview": True,
            }
            if parse_mode:
                params["parse_mode"] = parse_mode
            if reply_markup:
                params["reply_markup"] = reply_markup
            try:
                await self.call("sendMessage", **params)
            except BotAPIError as exc:
                # A 400 is usually our HTML; a network error is not — retrying the
                # same dead connection just doubles the wait.
                if "اتصال" not in str(exc) and "connect" not in str(exc).lower():
                    log.warning("sendMessage failed (%s); retrying as plain text", exc)
                    params.pop("parse_mode", None)
                    params.pop("reply_markup", None)
                    await self.call("sendMessage", **params)
                else:
                    raise

    async def send_sticker(
        self,
        chat_id: str | int,
        sticker: bytes,
        *,
        filename: str = "hourglass.webp",
    ) -> None:
        """Upload a static WebP sticker to Telegram without storing it on disk."""
        if not sticker or not sticker.startswith(b"RIFF") or b"WEBP" not in sticker[:16]:
            raise BotAPIError("فایل استیکر WebP معتبر نیست.")
        client = await self._get_client()
        url = f"{self.base_url}/bot{self.token}/sendSticker"
        try:
            response = await client.post(
                url,
                data={"chat_id": str(chat_id)},
                files={"sticker": (filename, sticker, "image/webp")},
            )
        except httpx.HTTPError as exc:  # pragma: no cover - network
            raise BotAPIError(self._scrub(f"ارسال استیکر ناموفق بود: {exc}")) from exc
        try:
            payload = response.json()
        except ValueError as exc:  # pragma: no cover
            raise BotAPIError(f"پاسخ نامعتبر تلگرام (HTTP {response.status_code})") from exc
        if response.status_code >= 400 or not payload.get("ok", False):
            raise BotAPIError(str(payload.get("description") or f"HTTP {response.status_code}"))

    async def delete_message(self, chat_id: str | int, message_id: int | str) -> None:
        """Best effort: remove a message (used to wipe passwords/codes the user typed)."""
        try:
            await self.call("deleteMessage", chat_id=str(chat_id), message_id=message_id)
        except BotAPIError as exc:  # pragma: no cover - already deleted / too old
            log.debug("deleteMessage failed: %s", exc)

    async def get_file(self, file_id: str) -> dict[str, Any]:
        return await self.call("getFile", file_id=file_id) or {}

    async def download_file(self, file_path: str, *, limit: int = 20 * 1024 * 1024) -> bytes:
        """Download a document the user sent (Telegram limits bot downloads to 20 MB)."""
        client = await self._get_client()
        url = f"{self.base_url}/file/bot{self.token}/{file_path}"
        try:
            response = await client.get(url)
        except httpx.HTTPError as exc:  # pragma: no cover - network
            raise BotAPIError(self._scrub(f"دانلود فایل ناموفق بود: {exc}")) from exc
        if response.status_code >= 400:
            raise BotAPIError(f"دانلود فایل ناموفق بود (HTTP {response.status_code})")
        if len(response.content) > limit:
            raise BotAPIError("فایل بزرگ‌تر از حد مجاز (۲۰ مگابایت) است.")
        return response.content

    async def answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            await self.call("answerCallbackQuery", callback_query_id=callback_id, text=text[:190])
        except BotAPIError as exc:  # pragma: no cover
            log.debug("answerCallbackQuery failed: %s", exc)

    async def send_document(
        self,
        chat_id: str | int,
        file_path: str | Path,
        *,
        caption: str = "",
        filename: str | None = None,
    ) -> None:
        """Send a file as document (for log download)."""
        from pathlib import Path as _P

        fp = _P(file_path)
        if not fp.exists():
            raise BotAPIError(f"فایل یافت نشد: {file_path}")
        client = await self._get_client()
        url = f"{self.base_url}/bot{self.token}/sendDocument"
        # Use httpx multipart upload
        try:
            with fp.open("rb") as f:
                files = {"document": (filename or fp.name, f, "application/octet-stream")}
                data = {"chat_id": str(chat_id)}
                if caption:
                    data["caption"] = caption[:1024]
                # httpx requires separate call for multipart
                resp = await client.post(url, data=data, files=files)
                try:
                    payload = resp.json()
                except ValueError as exc:
                    raise BotAPIError(f"پاسخ نامعتبر تلگرام (HTTP {resp.status_code})") from exc
                if resp.status_code >= 400 or not payload.get("ok", False):
                    raise BotAPIError(str(payload.get("description") or f"HTTP {resp.status_code}"))
        except httpx.HTTPError as exc:
            raise BotAPIError(self._scrub(f"ارسال فایل ناموفق بود: {exc}")) from exc

    async def set_commands(self) -> None:
        commands = [
            {"command": "start", "description": "منوی اصلی"},
            {"command": "status", "description": "وضعیت و تنظیمات فعلی"},
            {"command": "setup", "description": "راه‌اندازی گام‌به‌گام"},
            {"command": "style", "description": "تغییر لحن و سبک پیشنهاد"},
            {"command": "sites", "description": "سایت‌های فریلنسری و سوییچ"},
            {"command": "market", "description": "حساب سایت فعال (کوکی/رمز)"},
            {"command": "preview", "description": "دیدن یک پیشنهاد نمونه"},
            {"command": "proxy", "description": "پروکسی هوش مصنوعی (برای خطای ۴۰۳)"},
            {"command": "mode", "description": "آزمایشی / ارسال واقعی"},
            {"command": "run", "description": "شروع رصد خودکار"},
            {"command": "stop", "description": "توقف رصد"},
            {"command": "cancel", "description": "لغو کار جاری"},
            {"command": "help", "description": "راهنما"},
        ]
        try:
            await self.call("setMyCommands", commands=commands)
        except BotAPIError as exc:  # pragma: no cover
            log.debug("setMyCommands failed: %s", exc)


@dataclass
class Flow:
    name: str
    questions: list[Question] = field(default_factory=list)
    index: int = 0
    mark_complete: bool = False

    @property
    def current(self) -> Question | None:
        return self.questions[self.index] if self.index < len(self.questions) else None


HELP_TEXT = """<b>BidPilot — راهنمای حرفه‌ای</b>  <i>✦ دستیار هوشمند پیشنهاددهی</i>

<b>شروع سریع (۱ دقیقه)</b>
• /start — منوی اصلی حرفه‌ای (پروفایل، پلن، وضعیت زنده)
• /plans — پلن‌ها + پرداخت با ۴ درگاه سبک (زیبال/آی‌دی‌پی/نکست‌پی/زرین‌پال)
• /invite — باشگاه دعوت: لینک اختصاصی، ارتقای رایگان بدون خرید
• /account — حساب من + سقف‌های ساعتی/روزانه
• /status — داشبورد با گراف مصرف

<b>پرداخت — ۴ درگاه، احراز سبک</b>
• زیبال 💚، آی‌دی‌پی 💙، نکست‌پی 🧡، زرین‌پال 💛 — فقط موبایل+شبا (زیبال فوری)
• بدون کلید هم تست می‌شود (شبیه‌سازی). راهنما: /zarinpal

<b>دعوت دوستان — رایگان ارتقا بگیر 🎁</b>
• /invite → لینک <code>t.me/bot?start=ref_XXXX</code> + دکمه اشتراک
• ۳ دعوت=۷ روز استارتر · ۵=۱۵ روز · ۱۰=۳۰ روز حرفه‌ای · ۲۰=۳۰ روز سازمانی
• هر خرید دوست = +۷ روز همان پلن (نامحدود)

<b>هسته</b>
/setup — راه‌اندازی کامل
/run — 🚀 شروع رصد خودکار
/stop — ⏸ توقف
/style — لحن و درصد قیمت (۵۰٪ = نصف بودجه ثابت — اصلاح‌شده)
/profile, /llm, /market, /sites, /filters — پروفایل، هوش، سایت، فیلتر
/preview — پیش‌نمایش بدون ارسال
/mode, /proxy, /check, /test, /deps — حالت، پروکسی، تست‌ها
/settings, /cancel — تنظیمات، لغو

هر کاربر حساب و سقف جدا دارد: رایگان ۵/ساعت، پولی تا ۸۰/ساعت.
هیچ .env لازم نیست؛ همه امن در data/settings.json ذخیره می‌شود."""


def get_plan_title(plan_id: str | None) -> str:
    try:
        from .subscriptions.plans import get_plan

        return get_plan(plan_id or "free").title
    except Exception:  # noqa: BLE001
        return str(plan_id or "")


class BotService:
    """Command/flow engine. Transport is injected, which makes it testable."""

    def __init__(
        self,
        store: SettingsStore,
        api: TelegramAPI | Any,
        *,
        config_path: str = "config/config.yaml",
        log_fn: Callable[[str], None] | None = None,
        automation: Automation | None = None,
    ) -> None:
        self.store = store
        self.api = api
        self.config_path = config_path
        self._flows: dict[str, Flow] = {}
        #: chats in the middle of an AI-guided site login (see sitepath.login_wizard)
        self._login_wizards: dict[str, Any] = {}
        #: last projects read per chat (project selection for the test preview)
        self._project_cache: dict[str, list[Any]] = {}
        #: the proposal draft shown per chat (never sent)
        self._drafts: dict[str, dict[str, Any]] = {}
        #: chats that are typing a new proposal text
        self._draft_edit: set[str] = set()
        #: profile setup question in progress per chat
        self._profile_setup: dict[str, str] = {}
        #: chats that have asked to submit a custom marketplace URL.
        self._site_add_waiting: set[str] = set()
        #: the last transport error, surfaced by /status so a silent outage is visible
        self._last_send_error: str = ""
        self._log = log_fn or (lambda message: log.info("%s", message))
        #: background bidder, started from the chat with «شروع فعالیت»
        self.automation = automation or Automation(
            store=store, config_path=config_path, notify=self.notify_owner
        )
        #: the first runner is ``self.automation``; each further user gets their own
        self._runners: dict[str, Automation] = {}
        self._default_runner_owner: str | None = None
        self._refresh_payment_flags()
        # Cleanup old temp uploads on startup (resume PDFs are ephemeral)
        try:
            self._cleanup_old_uploads(max_age_hours=1)
        except Exception:
            pass
        # Setup professional file logging (admin toggle)
        try:
            from .logging_utils import setup_file_logging

            setup_file_logging(self.store)
            self._log_event("INFO", "system", "BotService initialized", chat_id="system")
        except Exception:
            pass

    @property
    def ux(self) -> TelegramUX:
        """Reactions, chat actions, status messages, send spacing (created on first use)."""
        ux = self.__dict__.get("_ux")
        if ux is None:
            ux = self.__dict__["_ux"] = TelegramUX(self.api)
        return ux

    # ------------------------------------------------------------- transport
    async def send(self, chat_id: str | int, text: str, reply_markup: dict | None = None) -> bool:
        """Send one message; a network hiccup must never kill the command.

        A flaky connection used to bubble ``BotAPIError`` out of ``/preview``
        (or any long handler), aborting it half-way and printing a traceback.
        The message is logged instead, and the caller keeps working.
        """
        try:
            if self.ux.enabled:
                await self.ux.queue.run(
                    chat_id, lambda: self.api.send_message(chat_id, text, reply_markup=reply_markup)
                )
            else:
                await self.api.send_message(chat_id, text, reply_markup=reply_markup)
            return True
        except BotAPIError as exc:
            self._last_send_error = str(exc)
            log.warning("Telegram send failed for %s: %s", chat_id, exc)
            return False
        except Exception as exc:  # pragma: no cover - defensive
            self._last_send_error = str(exc)
            log.warning("Telegram send failed for %s: %s", chat_id, exc)
            return False

    async def _send_operation_unavailable(
        self, chat_id: str | int, action: str, exc: Exception, *, message: str | None = None
    ) -> None:
        log.error(
            "User operation failed action=%s error_type=%s",
            action,
            type(exc).__name__,
            exc_info=log.isEnabledFor(logging.DEBUG),
        )
        await self.send(
            chat_id,
            message or "⚠️ انجام این کار فعلاً ممکن نشد. کمی بعد دوباره تلاش کن.",
        )

    async def notify_owner(self, text: str, chat_id: str | int | None = None) -> None:
        """Push a scheduler/CLI message: to ``chat_id`` alone when known, else to the configured chats."""
        if chat_id is not None:
            await self.send(str(chat_id), text)
            return
        for chat_id in self.store.get_list("telegram.chat_ids"):
            try:
                await self.send(str(chat_id), text)
            except Exception as exc:  # pragma: no cover - network
                log.warning("Could not notify %s: %s", chat_id, exc)

    # ------------------------------------------------------------ authorising
    def is_allowed(self, chat_id: str | int) -> bool:
        allowed = [str(c) for c in self.store.get_list("telegram.chat_ids")]
        if not allowed:
            save_chat_id(self.store, chat_id)
            self._log(f"first chat claimed as owner: {chat_id}")
            return True
        return str(chat_id) in allowed

    # --------------------------------------------------------------- polling
    async def run_forever(self, *, poll_timeout: int = 50) -> None:
        me = await self._wait_for_telegram()
        self._log(f"bot @{me.get('username', '?')} is listening")
        await self.api.set_commands()
        offset: int | None = None
        backoff = 3.0
        while True:
            try:
                updates = await self.api.get_updates(offset, timeout=poll_timeout)
                backoff = 3.0
            except BotAPIError as exc:  # pragma: no cover - network
                self._log(f"getUpdates failed: {exc}; retrying in {backoff:.0f}s")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            for update in updates:
                offset = int(update.get("update_id", 0)) + 1
                self._dispatch_update(update)

    # ------------------------------------------------------------ concurrency
    #: updates handled at the same time across ALL users (protects memory/CPU)
    MAX_CONCURRENT_UPDATES = 64
    #: commands/taps that must answer immediately even while this chat's earlier work is still running
    _IMMEDIATE_COMMANDS = frozenset({"/start", "/cancel", "/stop", "/status", "/help", "/menu"})

    def _update_chat_key(self, update: dict[str, Any]) -> str:
        callback = update.get("callback_query") or {}
        message = update.get("message") or update.get("edited_message") or callback.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        if chat_id is None:
            chat_id = (callback.get("from") or {}).get("id")
        return str(chat_id) if chat_id is not None else ""

    def _is_immediate_update(self, update: dict[str, Any]) -> bool:
        if update.get("callback_query"):
            return True
        text = str((update.get("message") or {}).get("text") or "").strip()
        return text.split("@", 1)[0].split(" ", 1)[0].lower() in self._IMMEDIATE_COMMANDS

    def _dispatch_update(self, update: dict[str, Any]) -> None:
        """Run each update as its own task: one user's slow work never blocks another user.

        Messages of the SAME chat stay in order (a login wizard's answers must not overtake each
        other); taps and a few control commands run immediately so «لغو» always works.
        """
        gate = getattr(self, "_update_gate", None)
        if gate is None:
            gate = self._update_gate = asyncio.Semaphore(self.MAX_CONCURRENT_UPDATES)
            self._chat_locks: dict[str, asyncio.Lock] = {}
            self._update_tasks: set[asyncio.Task] = set()
        chat_key = self._update_chat_key(update)
        immediate = self._is_immediate_update(update) or not chat_key
        lock = None if immediate else self._chat_locks.setdefault(chat_key, asyncio.Lock())

        async def _run() -> None:
            try:
                async with gate:
                    if lock is None:
                        await self._handle_with_ux(update)
                    else:
                        async with lock:
                            await self._handle_with_ux(update)
            except Exception:  # pragma: no cover - never kill the bot
                log.exception("Failed to handle update")
            finally:
                if lock is not None and not lock.locked() and not getattr(lock, "_waiters", None):
                    self._chat_locks.pop(chat_key, None)

        task = asyncio.create_task(_run())
        self._update_tasks.add(task)
        task.add_done_callback(self._update_tasks.discard)

    async def _handle_with_ux(self, update: dict[str, Any]) -> None:
        """``handle_update`` wrapped in ⏳ → ✅/❌ and a live chat action (messages only)."""
        message = update.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        message_id = message.get("message_id")
        if chat_id is None or not message_id or not self.ux.enabled:
            await self.handle_update(update)
            return
        action = "upload_document" if message.get("document") else "typing"
        async with self.ux.working(chat_id, message_id, action=action):
            await self.handle_update(update)

    async def _wait_for_telegram(self, *, attempts: int = 0) -> dict[str, Any]:
        """Retry ``getMe`` with backoff — a VPN that is still connecting is not fatal.

        The old behaviour raised on the first failure and the CLI exited with a
        traceback, which is a terrible first impression for «اتصال برقرار نشد».
        """
        from .network import check_telegram

        delay = 5.0
        tries = 0
        while True:
            try:
                return await self.api.get_me()
            except BotAPIError as exc:
                tries += 1
                ok, detail = await check_telegram(self.api.token, proxy=self.api.proxy)
                hint = ""
                if not ok and "توکن" in detail:
                    hint = (
                        "\n🔑 توکن رد شد. توکن را از @BotFather بگیر و در settings بگذار "
                        "(bidpilot settings set telegram.bot_token -v <TOKEN>)."
                    )
                else:
                    hint = (
                        "\n🔌 اتصال به api.telegram.org برقرار نشد. در ایران تلگرام بدون "
                        "VPN/پروکسی در دسترس نیست. VPN را روشن کن و آدرس پروکسی محلی را با "
                        "/proxy بده (یا: bidpilot settings set network.proxy http://127.0.0.1:10809)."
                    )
                self._last_send_error = str(exc)
                # WARNING (not INFO) on purpose: a dead connection must be visible
                # in the console of a user who never reads logs.
                log.warning("getMe failed (%s): %s%s", tries, exc, hint)
                if attempts and tries >= attempts:
                    raise
                await asyncio.sleep(delay)
                delay = min(delay * 1.6, 60.0)

    # --------------------------------------------------------------- updates
    async def handle_update(self, update: dict[str, Any]) -> None:
        if callback := update.get("callback_query"):
            await self._handle_callback(callback)
            return
        message = update.get("message") or update.get("edited_message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if chat_id is None:
            return
        # ── Professional logging: every incoming update (DEBUG) ──
        try:
            update_type = (
                "callback"
                if update.get("callback_query")
                else ("document" if (update.get("message") or {}).get("document") else "message")
            )
            incoming_text = str((update.get("message") or {}).get("text") or "")
            chat_key = str(chat_id)
            active_flow = self._flows.get(chat_key)
            active_question = getattr(active_flow, "current", None) if active_flow is not None else None
            is_secret_flow = getattr(active_question, "kind", "") == "secret"
            is_login_input = (
                chat_key in self._login_wizards and bool(incoming_text) and not incoming_text.startswith("/")
            )
            is_sensitive_input = is_secret_flow or is_login_input
            txt_preview = (
                "<redacted-user-secret>"
                if is_sensitive_input
                else str(incoming_text or update.get("callback_query", {}).get("data") or "")[:200]
            )
            self._log_event(
                "DEBUG",
                "update",
                f"incoming {update_type}",
                chat_id=str(chat_id),
                preview=txt_preview,
                preview_redacted=is_sensitive_input,
                raw_type=update_type,
            )
        except Exception:
            pass
        # ── maintenance mode (admin only) ──
        try:
            if self.store.get_bool("admin.maintenance"):
                from .admin import is_admin as _is_admin

                if not _is_admin(chat_id, self.store):
                    await self.send(
                        chat_id,
                        "🚧 ربات در حال نگهداری است — بزودی برمی‌گردیم.\n<i>ادمین: /admin → خاموش کردن نگهداری</i>",
                    )
                    return
        except Exception:
            pass
        if message.get("document"):
            if not self.is_allowed(chat_id):
                try:
                    save_chat_id(self.store, str(chat_id))
                except Exception:
                    return
            await self._handle_document(message, str(chat_id))
            return
        text = (message.get("text") or "").strip()
        if not text:
            return
        if str(chat_id) in self._profile_setup and (not text.startswith("/") or text == "/skip"):
            await self._profile_answer(str(chat_id), text)
            return
        if not text.startswith("/") and str(chat_id) in self._draft_edit:
            await self._apply_draft_edit(str(chat_id), text)
            return
        # ── Admin pending input (price/period/limits) ──
        try:
            chat_str_tmp = str(chat_id)
            in_flow_tmp = chat_str_tmp in self._flows and self._flows[chat_str_tmp].current is not None
            if not in_flow_tmp:
                pending_key = self.store.get(f"admin.pending_input:{chat_id}")
                if pending_key and self._require_admin(str(chat_id)):
                    low = text.lower().strip()
                    if low.startswith("/cancel") or low == "cancel" or low == "لغو":
                        self.store.delete(f"admin.pending_input:{chat_id}")
                        await self.send(chat_id, "❌ لغو شد — مقدار قبلی حفظ شد.")
                        return
                    if not text.startswith("/"):
                        # Validate and store pending admin value
                        try:
                            clean = text.replace(",", "").replace("٬", "").replace(" ", "").strip()
                            # Numeric fields
                            if any(
                                k in str(pending_key)
                                for k in [
                                    "price_toman",
                                    "period_days",
                                    "max_bids",
                                    "min_seconds",
                                    "max_projects",
                                    "max_active",
                                    "commission_percent",
                                    "discount_percent",
                                ]
                            ):
                                val = int(clean)
                                if val < 0:
                                    raise ValueError("مقدار عددی نباید منفی باشد")
                                pending_parts = str(pending_key).split(".")
                                if (
                                    len(pending_parts) == 5
                                    and pending_parts[:2] == ["admin", "plans"]
                                    and pending_parts[3] == "limits"
                                ):
                                    from .subscriptions.plans import set_plan_limit_override

                                    val = set_plan_limit_override(
                                        self.store, pending_parts[2], pending_parts[4], val
                                    )
                                elif pending_parts[-1] == "period_days" and val == 0:
                                    raise ValueError("دوره پلن باید بزرگ‌تر از صفر باشد")
                                self.store.set(str(pending_key), val)
                                display_val = str(val)
                            else:
                                self.store.set(str(pending_key), text)
                                display_val = text
                            self._log_admin_action(
                                chat_id, "pending_input", key=str(pending_key), value=display_val
                            )
                            self.store.delete(f"admin.pending_input:{chat_id}")
                            await self.send(
                                chat_id,
                                f"✅ ذخیره شد: <code>{esc(str(pending_key))} = {esc(display_val)}</code>",
                            )
                            return
                        except ValueError as exc:
                            pending_text = str(pending_key)
                            plan_numeric_input = (
                                pending_text.startswith("admin.plans.") and clean.lstrip("-").isdigit()
                            )
                            if plan_numeric_input:
                                message = f"❌ {escape(str(exc))} — مقدار قبلی حفظ شد."
                            else:
                                message = (
                                    f"❌ مقدار نامعتبر: <code>{esc(text)}</code> — فقط عدد بفرست "
                                    "(مثلا 350000).\nلغو: /cancel"
                                )
                            await self.send(chat_id, message)
                            return
                        except Exception as e:
                            await self._send_operation_unavailable(chat_id, "setting_update", e)
                            return
        except Exception:
            pass
        if not self.is_allowed(chat_id):
            # Referral / public onboarding: let anyone join via /start (esp. /start ref_...)
            # Otherwise the invite link is useless. Auto-add them to allowed list.
            lower = text.lower()
            is_public_entry = (
                lower.startswith("/start") or lower.startswith("/help") or lower.startswith("/plans")
            )
            if is_public_entry:
                try:
                    save_chat_id(self.store, str(chat_id))
                    self._log(f"new user auto-added (public entry): {chat_id} via {text[:30]}")
                except Exception:
                    pass
            else:
                await self.send(
                    chat_id,
                    "⛔ این چت مجاز نیست.\n"
                    f"chat_id تو: <code>{escape(str(chat_id))}</code>\n"
                    "برای اجازه‌دادن، مالک باید این شناسه را در تنظیمات اضافه کند.\n"
                    "<i>نکته: برای دعوت دوستان، از <code>/start</code> با لینک دعوت استفاده کن.</i>",
                )
                return
        # Cancellation must reach the conversation owner before onboarding gates.
        # Admin pending-input cancellation is handled above; site-add has its own state.
        if text.split(maxsplit=1)[0].lower() == "/cancel":
            chat_key = str(chat_id)
            if chat_key in self._site_add_waiting:
                self._site_add_waiting.discard(chat_key)
                await self.send(chat_id, "افزودن سایت لغو شد.")
                return
            await self.handle_command(chat_key, "/cancel", "")
            return

        # ── Onboarding gate: no dashboard/op before LLM+Profile verified ──
        try:
            chat_str = str(chat_id)
            in_flow = chat_str in self._flows and self._flows[chat_str].current is not None
            if not in_flow and is_onboarding_blocked(self.store, chat_str):
                low = text.lower()
                # Only block operational commands; allow informational ones to pass through
                blocked_in_update = (
                    "/preview",
                    "/run",
                    "/filters",
                    "/mode",
                    "/live",
                    "/scheduler",
                    "/autopilot",
                    "/market",
                    "/status",
                )
                if any(low.startswith(b) for b in blocked_in_update):
                    await self.send(
                        chat_str,
                        "⚠️ اول باید مراحل ۱ و ۲ را کامل کنی — کلید هوش مصنوعی و پروفایل.\n/llm را بزن تا کلیدت را ثبت و تأیید کنی.",
                    )
                    await self._enforce_onboarding(chat_str)
                    return
                if low.startswith("/start") or low.startswith("/llm"):
                    await self._enforce_onboarding(chat_str)
                    return
                # For other commands like /status,/help,/deps let them through (don't enforce)
                if low.startswith("/"):
                    pass
                else:
                    # Plain text outside flow while blocked — nudge to onboarding
                    # but don't block if it's not operational
                    pass

        except Exception:
            pass
        chat_key = str(chat_id)
        if chat_key in self._site_add_waiting:
            if text.lower().split(maxsplit=1)[0] in {"/cancel", "لغو", "cancel"}:
                self._site_add_waiting.discard(chat_key)
                await self.send(chat_id, "افزودن سایت لغو شد.")
                return
            if not text.startswith("/"):
                await self._process_site_add_input(chat_key, text)
                return
            self._site_add_waiting.discard(chat_key)
        if text.startswith("/"):
            command, _, rest = text.partition(" ")
            await self.handle_command(str(chat_id), command.lower(), rest.strip())
            return
        await self.handle_text(str(chat_id), text, message_id=message.get("message_id"))

    async def _help_callback(self, callback: dict[str, Any], data: str) -> None:
        """Open a /help section in place (edit the menu message; send if it can't be edited)."""
        message = callback.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        shown = help_section(data.split(":", 1)[1], HELP_TEXT)
        if shown is None or chat_id is None:
            return
        text, markup = shown
        message_id = message.get("message_id")
        if message_id and self.ux.enabled:
            result = await self.ux._call(
                "editMessageText",
                chat_id=str(chat_id),
                message_id=message_id,
                text=text,
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=markup,
            )
            if result is not None:
                return
        await self.send(chat_id, text, markup)

    #: long jobs the «توقف / وضعیت / تلاش دوباره» buttons may re-run (job id -> command)
    JOB_COMMANDS = {"preview": "/preview", "run": "/run"}

    async def _job_callback(self, chat: str, data: str) -> None:
        """``job:<stop|status|retry>:<job>`` — answered first by the caller, then routed to the command."""
        parts = (data.split(":") + ["", "", ""])[:3]
        verb, job = parts[1], parts[2]
        command = {"stop": "/stop", "status": "/status"}.get(verb)
        if verb == "retry":
            command = self.JOB_COMMANDS.get(job)
        if not command:
            return
        await self.handle_update(
            {"message": {"chat": {"id": int(chat) if chat.lstrip("-").isdigit() else chat}, "text": command}}
        )

    async def _handle_callback(self, callback: dict[str, Any]) -> None:
        data = str(callback.get("data") or "")
        message = callback.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        callback_id = str(callback.get("id") or "")
        if chat_id is None:
            return
        try:
            self._log_event(
                "DEBUG", "callback", f"callback {data[:80]}", chat_id=str(chat_id), data=data[:200]
            )
        except Exception:
            pass
        await self.api.answer_callback(callback_id)
        if not self.is_allowed(chat_id):
            # Allow callbacks from newly auto-added users (e.g. after /start ref_...)
            try:
                save_chat_id(self.store, str(chat_id))
            except Exception:
                return
        chat = str(chat_id)

        if data.startswith("help:"):
            await self._help_callback(callback, data)
            return
        if data.startswith("job:"):
            await self._job_callback(chat, data)
            return

        # Admin panel — exclusive to owner, intercepted before other handlers
        if data.startswith("site-review:"):
            await self._site_review_callback(chat, data)
            return
        if data == "sites:add":
            await self._begin_site_add(chat)
            return
        if data.startswith("admin:"):
            await self._handle_admin_callback(chat, data)
            return

        if data.startswith("ch:"):
            _, index, choice_index = (data.split(":") + ["", "", ""])[:3]
            flow = self._flows.get(chat)
            if not flow or str(flow.index) != index:
                await self.send(
                    chat_id,
                    "این دکمه مربوط به مرحلهٔ قبلی است و دیگر فعال نیست؛ برای شروع دوباره /market را بزن.",
                )
                return
            question = flow.current
            if question is None:
                return
            choices = question.choice_list(self.store)
            try:
                position = int(choice_index)
                value = choices[position].value
            except (ValueError, IndexError):
                await self.send(chat_id, "گزینه نامعتبر است.")
                return
            await self._consume_answer(chat, value)
            return

        if data.startswith("login:"):
            site = data.split(":", 1)[1].strip().lower()
            from .user_sites import user_sites

            if not site or site not in user_sites(self.store, chat):
                await self.send(chat_id, "انتخاب سایت معتبر نیست؛ دوباره /market را اجرا کن.")
                return
            await self._run_browser_login(chat, site)
            return

        if data in {"profile:setup", "profile:skip", "profile:edit"} or data.startswith("profile:field:"):
            await self._profile_callback(chat, data)
            return

        if data.startswith("menu:"):
            await self._menu_callback(chat, data)
            return

        if data.startswith("jobs:"):
            await self._jobs_callback(chat, data)
            return

        if data.startswith("projects:site:"):
            await self._show_site_projects(chat, data.split(":", 2)[2])
            return

        if data.startswith("draft:"):
            await self._draft_callback(chat, data)
            return

        if data.startswith("login-retry:"):
            site = data.split(":", 1)[1].strip().lower()
            from .user_sites import user_sites

            if not site or site not in user_sites(self.store, chat):
                await self.send(chat_id, "انتخاب سایت معتبر نیست؛ دوباره /market را اجرا کن.")
                return
            await self._start_smart_login(chat, site)
            return

        if data.startswith("site:"):
            await self._cmd_site(chat, data.split(":", 1)[1])
            return

        if data == "run:ask":
            await self._cmd_run(chat)
            return
        if data == "run:confirm":
            await self._start_work(chat)
            return
        if data == "run:stop":
            await self._cmd_stop(chat)
            return
        if data == "cmd:profile":
            await self.handle_command(chat, "/profile", "")
            return
        if data.startswith("dep:"):
            await self._install_dep(chat, data.split(":", 1)[1])
            return
        if data == "llm:proxy":
            from .onboarding import proxy_questions

            await self._start_flow(chat, "proxy", proxy_questions(self.store))
            return
        if data == "llm:test":
            await self._cmd_test(chat)
            return
        if data == "cmd:llm":
            await self.handle_command(chat, "/llm", "")
            return
        if data == "profile:retry":
            await self._retry_profile_import(chat)
            return
        if data == "profile:restart":
            from .profile_import import clear_pending_import, pending_import

            scoped_pending = pending_import(self.store, chat_id=chat, include_global=False)
            clear_pending_import(self.store, chat_id=chat, include_global=scoped_pending is None)
            await self._start_profile_onboarding(chat)
            return
        if data == "cmd:check":
            await self._cmd_check(chat)
            return
        if data == "cmd:run":
            await self._cmd_run(chat)
            return
        if data == "cmd:mode":
            await self.handle_command(chat, "/mode", "")
            return

        if data == "cmd:status":
            await self.handle_command(chat, "/status", "")
        elif data == "cmd:setup":
            await self.handle_command(chat, "/setup", "")
        elif data == "cmd:style":
            await self.handle_command(chat, "/style", "")
        elif data == "cmd:preview":
            await self.handle_command(chat, "/preview", "")
        elif data == "cmd:filters":
            await self.handle_command(chat, "/filters", "")
        elif data == "cmd:sites":
            await self.handle_command(chat, "/sites", "")
        elif data == "cmd:market":
            await self.handle_command(chat, "/market", "")
        elif data == "cmd:plans":
            await self.handle_command(chat, "/plans", "")
        elif data == "cmd:home":
            await self.handle_command(chat, "/start", "")
        elif data.startswith("plan:"):
            await self._cmd_plan_detail(chat, data.split(":", 1)[1])
        elif data.startswith("pay_pick:"):
            await self._cmd_pick_gateway(chat, data.split(":", 1)[1])
        elif data.startswith("buy:"):
            parts = data.split(":", 2)
            if len(parts) == 3:
                await self._cmd_buy(chat, parts[1], gateway=parts[2])
            else:
                await self._cmd_buy(chat, parts[1])
        elif data.startswith("verify:"):
            await self._cmd_verify(chat, data.split(":", 1)[1])
        elif data.startswith("ref:copy:"):
            await self._cmd_ref_copy(chat, data.split(":", 2)[1])
        elif data == "cmd:invite":
            await self._cmd_invite(chat)
        elif data == "zarinpal:guide":
            await self._cmd_zarinpal_guide(chat)
        elif data == "payments:history":
            await self._cmd_payments(chat)
        elif data == "plans:compare":
            from .bot_ui import compare_table_text

            await self.send(
                chat_id,
                compare_table_text(),
                {"inline_keyboard": [[{"text": "↩️ پلن‌ها", "callback_data": "cmd:plans"}]]},
            )
        elif data.startswith("flt:"):
            await self._toggle_filter(chat, data.split(":", 1)[1])
        elif data == "cmd:help":
            await self.send(chat_id, HELP_TEXT)
        elif data == "cmd:cancel":
            await self.handle_command(chat, "/cancel", "")

    # -------------------------------------------------------------- commands
    async def handle_command(self, chat_id: str, command: str, rest: str = "") -> None:
        try:
            self._log_event(
                "INFO",
                "command",
                f"command {command}",
                chat_id=str(chat_id),
                command=command,
                rest=rest[:200] if rest else "",
            )
        except Exception:
            pass
        # Cancellation has priority over onboarding and active conversations so
        # /cancel closes the selected-site login wizard and any stale setup flow once.
        if command.lower() == "/cancel":
            login_cancelled = await self._cancel_login_wizard(chat_id)
            flow_cancelled = self._flows.pop(chat_id, None) is not None
            try:
                self._log_event(
                    "INFO",
                    "conversation",
                    "user cancelled active flow",
                    chat_id=str(chat_id),
                    login_wizard=login_cancelled,
                    onboarding_flow=flow_cancelled,
                )
            except Exception:
                pass
            if login_cancelled:
                await self.send(chat_id, "ورود لغو شد. هر وقت خواستی دوباره /market.")
            elif flow_cancelled:
                await self.send(chat_id, "لغو شد. هر وقت خواستی /setup یا /help.")
            else:
                await self.send(chat_id, "چیزی در جریان نیست. /help")
            return

        # ── Gate: block all ops until LLM verified (Step 1) ──
        try:
            if is_onboarding_blocked(self.store, chat_id):
                # Operational commands that must be blocked until onboarding done;
                # informational/help commands remain allowed so tests and user can still navigate
                blocked_ops = {
                    "/preview",
                    "/run",
                    "/filters",
                    "/mode",
                    "/live",
                    "/scheduler",
                    "/autopilot",
                    "/market",
                    "/sites",
                    "/credentials",
                    "/setup",
                    "/status",
                }
                if command.lower() in blocked_ops:
                    await self.send(
                        chat_id,
                        "⚠️ اول باید مراحل ۱ و ۲ را کامل کنی — کلید هوش مصنوعی و پروفایل.\n/llm را بزن تا کلیدت را ثبت و تأیید کنی.",
                    )
                    await self._enforce_onboarding(chat_id)
                    return
                if command.lower() == "/cancel":
                    # Respect block: don't let cancel escape onboarding
                    if chat_id in self._flows:
                        self._flows.pop(chat_id, None)
                        await self.send(chat_id, "لغو شد — ولی برای ادامه باید مراحل را کامل کنی.")
                    await self._enforce_onboarding(chat_id)
                    return
        except Exception:
            pass
        if command in {"/start", "/menu"}:
            await self._cmd_start(chat_id, rest)
        elif command == "/help":
            text, markup = help_menu()
            await self.send(chat_id, text, markup)
        elif command == "/setup":
            await self._start_flow(chat_id, "setup", all_questions(self.store), mark_complete=True)
        elif command in {"/style", "/tone"}:
            # tone + writing instructions + the share of the budget we bid
            await self._start_flow(
                chat_id, "style", [*style_questions(self.store), *pricing_questions(self.store)]
            )
        elif command == "/profile":
            if is_llm_onboarding_done(self.store, chat_id):
                await self._cmd_profile(chat_id)
            else:
                await self.send(chat_id, "⚠️ اول باید کلید هوش مصنوعی را تأیید کنی: /llm")
                await self._start_llm_onboarding(chat_id)
            return
        elif command == "/llm":
            # Per-user LLM onboarding (isolated)
            await self._start_llm_onboarding(chat_id)
            return
        elif command == "/proxy":
            from .onboarding import proxy_questions

            await self._start_flow(chat_id, "proxy", proxy_questions(self.store))
        elif command == "/market":
            from .onboarding import marketplace_login_site_questions

            await self._start_flow(
                chat_id, "market_login_site", marketplace_login_site_questions(self.store, chat_id)
            )
        elif command == "/sites":
            await self._cmd_sites(chat_id)
        elif command == "/addsite":
            if rest:
                await self._process_site_add_input(chat_id, rest)
            else:
                await self._begin_site_add(chat_id)
        elif command == "/site":
            await self._cmd_site(chat_id, rest)
        elif command == "/mode":
            await self._start_flow(chat_id, "mode", mode_questions(self.store))
        elif command == "/status":
            await self._cmd_status(chat_id)
        elif command == "/preview":
            await self._cmd_preview(chat_id)
        elif command == "/filters":
            await self._cmd_filters(chat_id)
        elif command == "/deps":
            await self._cmd_deps(chat_id)
        elif command == "/test":
            await self._cmd_test(chat_id)
        elif command == "/run":
            await self._cmd_run(chat_id)
        elif command == "/stop":
            await self._cmd_stop(chat_id)
        elif command == "/check":
            await self._cmd_check(chat_id)
        elif command == "/settings":
            await self._cmd_settings(chat_id)
        elif command == "/skip":
            flow = self._flows.get(chat_id)
            if flow is not None and flow.current is not None:
                await self._consume_answer(chat_id, "/skip")
            else:
                await self.send(chat_id, "الان پرسشی در جریان نیست.")
        elif command in {"/invite", "/referral", "/دعوت", "/باشگاه", "/affiliate"}:
            await self._cmd_invite(chat_id)
        elif command in {"/plans", "/plan", "/subscription", "/اشتراک"}:
            await self._cmd_plans(chat_id)
        elif command in {"/account", "/اکانت", "/myplan"}:
            await self._cmd_account(chat_id)
        elif command == "/zarinpal":
            await self._cmd_zarinpal_guide(chat_id)
        elif command.startswith("/buy"):
            _parts = (rest or "starter").strip().split()
            _plan = _parts[0] if _parts else "starter"
            _gw = _parts[1] if len(_parts) > 1 else None
            if _gw:
                await self._cmd_buy(chat_id, _plan, gateway=_gw)
            else:
                await self._cmd_buy(chat_id, _plan)
        elif command in {"/admin", "/panel", "/پنل"}:
            if not self._require_admin(chat_id):
                await self.send(chat_id, "⛔ فقط ادمین (7806301378) دسترسی دارد.")
                return
            stats = await self._admin_stats()
            from .admin import admin_main_keyboard, admin_main_text

            await self.send(chat_id, admin_main_text(stats), admin_main_keyboard())
        elif command.startswith("/admin_set"):
            if not self._require_admin(chat_id):
                await self.send(chat_id, "⛔ فقط ادمین.")
                return
            await self._handle_admin_set(chat_id, rest)
        elif command.startswith("/admin_search"):
            if not self._require_admin(chat_id):
                await self.send(chat_id, "⛔ فقط ادمین.")
                return
            await self._handle_admin_search(chat_id, rest)
        elif command.startswith("/admin_user"):
            if not self._require_admin(chat_id):
                await self.send(chat_id, "⛔ فقط ادمین.")
                return
            target = (rest or "").strip().split()[0] if rest else ""
            if not target:
                await self.send(chat_id, "مثال: <code>/admin_user 8697160216</code>")
                return
            await self._handle_admin_callback(chat_id, f"admin:user:{target}")
        elif command.startswith("/broadcast"):
            if not self._require_admin(chat_id):
                await self.send(chat_id, "⛔ فقط ادمین.")
                return
            await self._handle_broadcast(chat_id, rest)
        else:
            await self.send(chat_id, "این دستور را نمی‌شناسم.\n\n" + HELP_TEXT)

    # ------------------------------------------------------- documents/profile
    async def _handle_document(self, message: dict[str, Any], chat_id: str) -> None:
        """A PDF resume the user sent while the profile flow waits for a file."""
        flow = self._flows.get(chat_id)
        question = flow.current if flow else None
        document = message.get("document") or {}
        name = str(document.get("file_name") or "resume.pdf")
        mime = str(document.get("mime_type") or "")
        size = int(document.get("file_size") or 0)

        if question is None or question.kind != "file":
            await self.send(
                chat_id,
                "فایل گرفتم، ولی الان جایی برای آن باز نیست.\nبرای ساختن پروفایل از رزومه: /profile",
            )
            return
        if not (mime == "application/pdf" or name.lower().endswith(".pdf")):
            await self.send(chat_id, "⚠️ فقط فایل PDF پذیرفته می‌شود (نه عکس، نه Word).")
            return
        if size and size > 20 * 1024 * 1024:
            await self.send(chat_id, "⚠️ فایل بزرگ‌تر از ۲۰ مگابایت است. نسخه‌ی کوچک‌تر بفرست.")
            return

        file_id = str(document.get("file_id") or "")
        await self.send(chat_id, "📄 فایل رسید؛ دارم می‌خوانم و تحلیل می‌کنم…")
        try:
            info = await self.api.get_file(file_id)
            remote_path = str(info.get("file_path") or "")
            data = await self.api.download_file(remote_path)
        except Exception as exc:
            await self._send_operation_unavailable(
                chat_id,
                "profile_file_download",
                exc,
                message="⚠️ دریافت فایل انجام نشد. دوباره فایل را بفرست یا از /profile لینک بده.",
            )
            return

        # Use unique temp name per user to avoid collisions and mark as temp for cleanup
        import time

        safe_name = "".join(c if c.isalnum() or c in "._-" else "_" for c in name)[:60]
        target = self._uploads_dir() / f"tmp_{chat_id}_{int(time.time() * 1000)}_{safe_name}"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        except OSError as exc:
            await self._send_operation_unavailable(
                chat_id,
                "profile_file_save",
                exc,
                message="⚠️ ذخیرهٔ فایل انجام نشد. دوباره فایل را بفرست.",
            )
            return

        await self._consume_answer(chat_id, str(target))

    async def _ensure_pdf_reader(self, chat_id: str) -> bool:
        """Install ``pypdf`` on the spot instead of telling the user "pip install"."""
        from .deps import ensure, has

        if has("pypdf"):
            return True
        await self.send(
            chat_id,
            "📄 دارم فایل PDF را آماده می‌کنم…",
        )
        ok, _detail = await asyncio.to_thread(ensure, "pypdf")
        if ok:
            await self.send(chat_id, "✅ نصب شد؛ حالا فایل را می‌خوانم…")
            return True
        self._note_import_error("PDF reader unavailable", chat_id)
        await self.send(
            chat_id,
            "⚠️ در حال حاضر خواندن فایل PDF ممکن نیست. می‌توانی از /profile لینک بدهی یا اطلاعات را دستی وارد کنی.",
        )
        return False

    def _note_import_error(self, message: str, chat_id: str | int | None = None) -> None:
        safe_message = "خواندن فایل یا لینک پروفایل انجام نشد."
        try:
            if chat_id is not None:
                try:
                    from .per_user import set_user

                    set_user(self.store, str(chat_id), "profile.import_error", safe_message)
                    return
                except Exception:
                    pass
            self.store.set("profile.import_error", safe_message)
        except Exception:
            log.warning("Could not store the profile import error")
        log.debug("Profile import issue recorded for chat=%s", chat_id or "shared")

    def _uploads_dir(self):
        from pathlib import Path

        base = getattr(self.store, "path", None)
        root = Path(base).parent if base else Path("data")
        return root / "uploads"

    async def _import_profile_from_pending(self, chat_id: str) -> None:
        """Run the queued resume/URL import and tell the user exactly what was extracted."""
        from .profile_import import (
            ProfileImportError,
            pending_import,
            run_pending_import,
            summary_text,
        )

        scoped_pending = pending_import(self.store, chat_id=chat_id, include_global=False)
        pending = scoped_pending or pending_import(self.store)
        if not pending:
            return
        # Keep path for cleanup before we clear pending
        pending_path = pending.get("value") if pending.get("type") == "file" else None
        if pending["type"] == "file" and not await self._ensure_pdf_reader(chat_id):
            return
        await self.send(chat_id, "🤖 دارم متن را با هوش مصنوعی شخصی تو تحلیل می‌کنم…")
        try:
            result = await run_pending_import(self.store, save_dir=self._uploads_dir(), chat_id=chat_id)
            if result is None:
                # fallback global
                result = await run_pending_import(self.store, save_dir=self._uploads_dir())
        except ProfileImportError as exc:
            self._note_import_error(str(exc), chat_id)
            await self.send(
                chat_id,
                "⚠️ خواندن فایل یا لینک پروفایل انجام نشد؛ اطلاعات قبلی محفوظ ماند. "
                "پس از بررسی فایل، تلاش دوباره را بزن.",
                {"inline_keyboard": [[{"text": "🔁 تلاش دوباره", "callback_data": "profile:retry"}]]},
            )
            return
        except Exception as exc:
            log.error(
                "Profile import failed error_type=%s",
                type(exc).__name__,
                exc_info=log.isEnabledFor(logging.DEBUG),
            )
            self._note_import_error(f"تحلیل انجام نشد: {exc}", chat_id)
            await self.send(
                chat_id,
                "⚠️ تحلیل پروفایل انجام نشد؛ اطلاعات قبلی محفوظ ماند. کمی بعد دوباره تلاش کن.",
                {"inline_keyboard": [[{"text": "🔁 تلاش دوباره", "callback_data": "profile:retry"}]]},
            )
            return

        if result is None:
            self._cleanup_upload_file(pending_path)
            return
        from .profile_import import clear_import_error

        clear_import_error(self.store, chat_id=chat_id)
        if scoped_pending is None:
            clear_import_error(self.store)
        body = summary_text(result.fields)
        footer = (
            "🤖 استخراج با هوش مصنوعی انجام شد."
            if result.used_llm
            else "ℹ️ استخراج ساده (بدون هوش مصنوعی) انجام شد."
        )
        warnings = "\n".join(f"⚠️ {escape(w)}" for w in result.warnings)
        await self.send(
            chat_id,
            body
            + "\n\n"
            + footer
            + (("\n" + warnings) if warnings else "")
            + "\n\nاگر چیزی درست نیست، /profile را بزن و دستی اصلاح کن.",
        )
        # Cleanup: delete the uploaded PDF after successful extraction (privacy + disk)
        self._cleanup_upload_file(pending_path)
        # Clean only the resume path belonging to the queue that was imported.
        try:
            if scoped_pending is not None:
                old_path = self.store.get(f"users.{chat_id}.profile.resume_path")
                if old_path:
                    self._cleanup_upload_file(str(old_path))
                    from .per_user import delete_user

                    delete_user(self.store, chat_id, "profile.resume_path")
            else:
                old_path = self.store.get("profile.resume_path")
                if old_path:
                    self._cleanup_upload_file(str(old_path))
                    self.store.delete("profile.resume_path")
        except Exception:
            log.debug("Legacy resume cleanup skipped", exc_info=True)
        # Do not sweep the shared uploads directory here: it may contain another
        # user's queued file. The file just imported is already deleted above.

    def _cleanup_upload_file(self, path: str | None) -> None:
        """Delete one upload entry only when its resolved parent is inside uploads."""
        if not path:
            return
        try:
            from pathlib import Path as _P

            candidate = _P(str(path)).expanduser()
            uploads = self._uploads_dir().resolve()
            parent = candidate.parent.resolve()
            if parent != uploads and uploads not in parent.parents:
                return
            entry = parent / candidate.name
            # Unlink a symlink itself, never the target it points to.
            if entry.is_symlink() or entry.is_file():
                entry.unlink(missing_ok=True)
        except (OSError, RuntimeError, ValueError):
            log.debug("Upload cleanup skipped for an untrusted path", exc_info=True)

    def _cleanup_old_uploads(self, max_age_hours: int = 24) -> None:
        """Delete tmp_* files older than max_age_hours in uploads."""
        try:
            import time as _time

            uploads = self._uploads_dir()
            if not uploads.is_dir():
                return
            now = _time.time()
            for f in uploads.glob("tmp_*"):
                try:
                    if f.is_file() and now - f.stat().st_mtime > max_age_hours * 3600:
                        f.unlink(missing_ok=True)
                except Exception:
                    pass
            for f in uploads.glob("resume-*.pdf"):
                try:
                    if f.is_file() and now - f.stat().st_mtime > 7 * 24 * 3600:
                        f.unlink(missing_ok=True)
                except Exception:
                    pass
        except Exception:
            pass

    # ── Professional logging helpers ─────────────────────────────────
    def _log_event(self, level: str, category: str, message: str, **fields) -> None:
        """Detailed, scrubbed logging for admin toggle — never breaks main flow."""
        try:
            from .logging_utils import log_event, scrub_sensitive

            # Also scrub fields values that look like secrets
            safe_fields = {}
            for k, v in fields.items():
                try:
                    sv = str(v)
                    # Truncate overly long
                    if len(sv) > 500:
                        sv = sv[:500] + "…"
                    safe_fields[k] = scrub_sensitive(sv, self.store)
                except Exception:
                    safe_fields[k] = str(v)[:500]
            safe_msg = scrub_sensitive(message, self.store)
            log_event(log, level, category, safe_msg, store=self.store, **safe_fields)
        except Exception:
            pass

    def _log_admin_action(self, chat_id: str | int, action: str, **details) -> None:
        """Every admin change is logged at INFO — even minor ones."""
        try:
            old_vals = {}
            # If details contain key/new_value, fetch old for audit
            if "key" in details:
                try:
                    old_vals["old"] = str(self.store.get(details["key"]) or "—")[:300]
                except Exception:
                    pass
            self._log_event(
                "INFO",
                "admin",
                f"admin:{action} by {chat_id}",
                chat_id=str(chat_id),
                action=action,
                **details,
                **old_vals,
            )
        except Exception:
            pass

    def _refresh_logging(self) -> None:
        """Re-apply file handler after toggle/level change (no restart needed)."""
        try:
            from .logging_utils import setup_file_logging

            setup_file_logging(self.store)
            self._log_event(
                "INFO",
                "system",
                "logging reconfigured",
                enabled=str(self.store.get("admin.logging.enabled")),
                log_level=str(self.store.get("admin.logging.level") or "DEBUG"),
            )
        except Exception as e:
            log.warning("Refresh logging failed: %s", e)

    # ------------------------------------------------------------- runners
    def _refresh_payment_flags(self) -> None:
        from .subscriptions.manager import SubscriptionManager

        SubscriptionManager.allow_simulated = bool(self.store.get("payments.allow_simulated"))

    def _runner(self, chat_id: str | int) -> Automation:
        """The bidder of ``chat_id``. Every user runs independently of the others.

        There used to be one shared runner: while user A was running, user B's /run
        answered with A's status and B could never start, stop or see anything of
        their own. The first user reuses ``self.automation``; others get their own.
        """
        cid = str(chat_id)
        found = self._runners.get(cid)
        if found is not None:
            return found
        base = self.automation
        if self._default_runner_owner is None and not base.running:
            self._default_runner_owner = cid
            self._runners[cid] = base
            return base
        runner = Automation(
            store=self.store,
            config_path=base.config_path,
            notify=base.notify,
            interval=base.interval,
            sources=list(base.sources) if base.sources else None,
        )
        self._runners[cid] = runner
        return runner

    # ------------------------------------------------------------ start/stop
    async def _entitlements(self, chat_id: str | int):
        from .subscriptions.entitlements import resolve_entitlements

        db_url = self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3"
        return await resolve_entitlements(str(db_url), chat_id)

    def _site_lines(self, sp) -> list[str]:
        """Which sites run / wait / lack an account — one clear line each."""
        lines: list[str] = []
        if sp.running:
            lines.append("🌐 سایت‌های فعال: " + "، ".join(escape(site_label(n)) for n in sp.running))
        for name in sp.missing_account:
            lines.append(
                f"🔑 «{escape(site_label(name))}» هنوز حساب ندارد (از /market وصلش کن) — فعلاً رد می‌شود."
            )
        for name in sp.paused_by_plan:
            lines.append(
                f"⏸ «{escape(site_label(name))}» بیشتر از ظرفیت پلنت است و منتظر ارتقا می‌ماند (/plans)."
            )
        return lines

    async def _cmd_run(self, chat_id: str) -> None:
        """«شروع فعالیت» — confirm what will happen, then start the bidder."""
        from .user_sites import plan_sites

        state = readiness(self.store)
        missing = missing_steps(self.store, chat_id=chat_id, include_recommended=False)
        ent = await self._entitlements(chat_id)
        sp = plan_sites(self.store, chat_id, ent)
        if not sp.any_runnable:
            names = sp.missing_account or [state["marketplace"]]
            await self.send(
                chat_id,
                "🔑 اول حساب سایت را وصل کن: /market\n"
                + "سایت‌های منتظر حساب: "
                + "، ".join(escape(site_label(n)) for n in names),
            )
            return
        if missing:
            await self.send(
                chat_id,
                "⚠️ هنوز این‌ها ناقص است:\n" + "\n".join(f"• {escape(m)}" for m in missing) + "\n\n/setup",
            )
            return
        runner = self._runner(chat_id)
        if runner.running:
            await self.send(chat_id, runner.status_text(), self._run_keyboard())
            return

        live = state["mode"] == "live"
        if live and not preview_is_fresh(self.store, chat_id=chat_id):
            await self.send(chat_id, self._need_test_text(), self._need_test_keyboard())
            return
        mode_line = (
            "🔴 <b>واقعی</b> — پیشنهادها روی سایت ثبت می‌شوند."
            if live
            else "🧪 <b>آزمایشی</b> — پیشنهادها ساخته می‌شوند ولی ارسال نمی‌شوند."
        )
        limits = self._limits()
        month = "نامحدود" if ent.monthly_unlimited else str(ent.per_month)
        site_block = "\n".join(self._site_lines(sp))
        await self.send(
            chat_id,
            "<b>آماده‌ی شروع</b>\n\n"
            f"{site_block}\n"
            f"💰 قیمت: {bid_percent(self.store)}٪ بودجه‌ی کارفرما\n"
            f"🎭 لحن: {escape(str(state['tone'] or 'پیش‌فرض'))}\n"
            f"⏱ فاصله‌ی بررسی: هر {limits['interval']} ثانیه\n"
            f"{ent.plan_badge} پلن «{escape(ent.plan_title)}»: {ent.per_hour} پیشنهاد در ساعت، "
            f"{ent.per_day} در روز، {month} در ماه\n\n"
            f"{mode_line}\n\n"
            "با «تأیید و شروع» رصد پروژه‌ها و ارسال پیشنهاد آغاز می‌شود.",
            {
                "inline_keyboard": [
                    [{"text": "🚀 تأیید و شروع", "callback_data": "run:confirm"}],
                    [
                        {"text": "🧪 تغییر به آزمایشی", "callback_data": "cmd:mode"}
                        if live
                        else {"text": "🔴 حالت واقعی", "callback_data": "cmd:mode"}
                    ],
                    [
                        {"text": "🌐 انتخاب سایت‌ها", "callback_data": "cmd:sites"},
                        {"text": "لغو", "callback_data": "cmd:cancel"},
                    ],
                ]
            },
        )

    def _limits(self) -> dict[str, Any]:
        try:
            from .config import load_config

            cfg = load_config(self.config_path, store=self.store)
            return {
                "interval": int(cfg.runtime.poll_interval_seconds or 120),
                "per_day": int(cfg.runtime.max_bids_per_day or 0),
                "per_hour": int(cfg.runtime.max_bids_per_hour or 0),
            }
        except Exception:  # pragma: no cover - broken config
            return {"interval": 120, "per_day": 0, "per_hour": 0}

    def _need_test_text(self) -> str:
        return (
            "<b>اول یک آزمایش بی‌خطر لازم است</b>\n\n"
            "حالت فعلی 🔴 <b>واقعی</b> است؛ یعنی هر پیشنهاد روی سایت ثبت می‌شود. "
            "تا وقتی یک پیش‌نمایش موفق یا یک دور 🧪 آزمایشی نبینم، ارسال واقعی را باز نمی‌کنم — "
            "این‌طور پیشنهادِ ناقص یا ناموفق روی حساب تو ثبت نمی‌شود.\n\n"
            "یکی از این دو را انتخاب کن:\n"
            "• 🧪 <b>پیش‌نمایش</b> — همین حالا یک پروژه گرفته می‌شود و پیشنهادش را می‌بینی (چیزی ارسال نمی‌شود).\n"
            "• 🔁 <b>حالت آزمایشی</b> — یک دور کامل بدون ارسال اجرا می‌شود.\n\n"
            "بعد از آن /run در حالت واقعی باز است."
        )

    @staticmethod
    def _need_test_keyboard() -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [{"text": "🧪 پیش‌نمایش همین حالا", "callback_data": "cmd:preview"}],
                [{"text": "🔁 اجرای یک دور آزمایشی", "callback_data": "cmd:mode"}],
                [{"text": "📊 وضعیت", "callback_data": "cmd:status"}],
            ]
        }

    async def _start_work(self, chat_id: str) -> None:
        from .user_sites import plan_sites

        runner = self._runner(chat_id)
        if runner.running:
            await self.send(chat_id, runner.status_text(), self._run_keyboard())
            return
        if self.store.get("runtime.submit_mode") == "live" and not preview_is_fresh(
            self.store, chat_id=chat_id
        ):
            await self.send(chat_id, self._need_test_text(), self._need_test_keyboard())
            return
        ent = await self._entitlements(chat_id)
        sp = plan_sites(self.store, chat_id, ent)
        sites = sp.running or [self.store.get("marketplace.name") or "parscoders"]
        await self.send(
            chat_id,
            "🔐 ورود به حساب " + ("همهٔ سایت‌ها" if len(sites) > 1 else "سایت") + " را یک‌بار بررسی می‌کنم…",
        )
        checks = await asyncio.gather(
            *(
                check_site(self.store, config_path=self.config_path, site=name, chat_id=chat_id)
                for name in sites
            )
        )
        good = [c for c in checks if c.ok]
        for check in checks:
            await self.send(chat_id, check.message())
        if not good:
            await self.send(
                chat_id,
                "⛔ <b>ورود به حساب تأیید نشد؛ جست‌وجو و ارسال پیشنهاد شروع نمی‌شود.</b>\n"
                "از /market کوکی/ورود را به‌روز کن، با /test دوباره بررسی کن و سپس /run را بزن.",
            )
            return
        if len(good) < len(checks):
            bad = "، ".join(escape(c.label) for c in checks if not c.ok)
            await self.send(
                chat_id, f"⚠️ فقط سایت‌های سالم شروع می‌شوند؛ «{bad}» بعد از درست‌شدن حسابش با /run اضافه می‌شود."
            )
        # Per-user isolation: use this chat's own LLM key and accounts
        ok, message = await runner.start(chat_id=chat_id)
        await self.send(
            chat_id,
            ("🚀 " if ok else "❌ ") + escape(message) + ("\n\nاولین نتیجه را همین‌جا می‌فرستم." if ok else ""),
            self._run_keyboard() if ok else None,
        )

    async def _cmd_stop(self, chat_id: str) -> None:
        ok, message = await self._runner(chat_id).stop()
        await self.send(chat_id, ("⏸ " if ok else "ℹ️ ") + escape(message), self._run_keyboard())

    # ----------------------------------------------------------- dependencies
    def _deps_text(self) -> str:
        from .deps import DEPENDENCIES, has, install_command

        lines = ["<b>📦 بسته‌های لازم</b>", ""]
        for dep in DEPENDENCIES:
            ok = has(dep.module)
            lines.append(f"{'✅' if ok else '❌'} <code>{escape(dep.package)}</code> — {escape(dep.why)}")
            if not ok:
                lines.append(f"    <code>{escape(install_command(dep.package))}</code>")
        if all(has(dep.module) for dep in DEPENDENCIES):
            lines += ["", "همه‌چیز نصب است؛ نه لازم است کاری کنی."]
        else:
            lines += ["", "دکمه‌ی زیر نصب خودکار را انجام می‌دهد (نصب در همان پایتونی که ربات با آن اجرا شده)."]
        return "\n".join(lines)

    def _deps_keyboard(self) -> dict[str, Any]:
        from .deps import missing

        rows = [
            [{"text": f"⬇️ نصب {dep.package}", "callback_data": f"dep:{dep.package}"}] for dep in missing()
        ]
        rows.append([{"text": "📊 وضعیت", "callback_data": "cmd:status"}])
        return {"inline_keyboard": rows}

    async def _cmd_deps(self, chat_id: str) -> None:
        await self.send(chat_id, self._deps_text(), self._deps_keyboard())

    async def _install_dep(self, chat_id: str, package: str) -> None:
        from .deps import ensure, has

        module = package.strip()
        if not module.isidentifier():
            await self.send(chat_id, "نام بسته نامعتبر است.")
            return
        await self.send(chat_id, f"⬇️ دارم <code>{escape(module)}</code> را نصب می‌کنم…")
        ok, _detail = await asyncio.to_thread(ensure, module)
        if ok or has(module):
            await self.send(chat_id, "✅ نصب شد.")
        else:
            from .deps import DEPENDENCIES, install_command

            dep = next((item for item in DEPENDENCIES if item.module == module), None)
            await self.send(
                chat_id,
                "❌ نصب خودکار نشد (اینترنت یا دسترسی نوشتن محیط مجازی).\n"
                "این دستور را در همان پوشه‌ی BidPilot اجرا کن:\n"
                f"<code>{escape(install_command(dep.package if dep else module))}</code>",
            )
        await self.send(chat_id, self._deps_text(), self._deps_keyboard())

    # ---------------------------------------------------------------- filters
    def _filter_view(self, chat_id: str | None = None) -> tuple[Any, Any]:
        """(config.filters, ProjectFilter) built exactly like the pipeline does.

        The skills and role always come from the acting user's own profile —
        the shared profile is never shown as if it were his.
        """
        from .config import load_config
        from .filters import ProjectFilter

        cfg = load_config(self.config_path, store=self.store)
        profile = cfg.profile
        if chat_id is not None:
            from .profile_store import user_profile

            profile = user_profile(self.store, chat_id)
        flt = ProjectFilter(
            cfg.filters,
            profile_skills=list(profile.skills_all),
            profile_role=profile.role,
        )
        return cfg.filters, flt

    @staticmethod
    def _rule_line(enabled: bool, title: str, why: str) -> str:
        return f"{'✅' if enabled else '⬜️'} <b>{escape(title)}</b>\n<i>{escape(why)}</i>"

    def _filters_text(self, chat_id: str | None = None) -> str:
        try:
            cfg, flt = self._filter_view(chat_id)
        except Exception as exc:  # broken config must not look like a crash
            log.error(
                "Could not render filters error_type=%s",
                type(exc).__name__,
                exc_info=log.isEnabledFor(logging.DEBUG),
            )
            return "⚠️ نمایش فیلترها فعلاً ممکن نیست. کمی بعد دوباره تلاش کن."
        lines = [
            "<b>🧹 فیلتر پروژه‌ها</b>",
            "",
            self._rule_line(
                bool(cfg.require_budget),
                "بودجه اجباری",
                "در ارسال واقعی، پروژه‌ای که بودجه‌اش اعلام نشده بررسی نمی‌شود (قیمت حدسی نمی‌دهم). "
                "پیش‌نمایش و حالت آزمایشی با قیمت پیش‌فرض ادامه می‌دهند.",
            ),
            "",
            self._rule_line(
                bool(cfg.require_skill_match),
                "تطابق مهارت",
                "پروژه باید دست‌کم یکی از مهارت‌های پروفایل تو را داشته باشد.",
            ),
            "",
            f"🧠 <b>مهارت‌هایی که از پروفایل خواندم:</b> {escape(flt.describe_keywords())}",
        ]
        if cfg.min_budget or cfg.max_budget:
            low = f"{cfg.min_budget:,}" if cfg.min_budget else "—"
            high = f"{cfg.max_budget:,}" if cfg.max_budget else "—"
            lines.append(f"💰 بازه‌ی بودجه: {low} تا {high} تومان")
        if cfg.exclude_keywords:
            lines.append("🚫 ممنوعه‌ها: " + escape("، ".join(cfg.exclude_keywords[:8])))
        if not flt.skill_keywords:
            lines += [
                "",
                "⚠️ پروفایل مهارتی خالی است؛ تا وقتی /profile را کامل نکنی هیچ پروژه‌ای قبول نمی‌شود.",
            ]
        lines += [
            "",
            "<i>مهارت‌ها از /profile می‌آیند؛ با دکمه‌ی زیر دوباره از پروفایل ساخته می‌شوند.</i>",
        ]
        return "\n".join(lines)

    @staticmethod
    def _filters_keyboard() -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [{"text": "🔁 بودجه اجباری", "callback_data": "flt:budget"}],
                [{"text": "🔁 تطابق مهارت", "callback_data": "flt:skill"}],
                [{"text": "♻️ بازسازی از پروفایل", "callback_data": "flt:derive"}],
                [{"text": "📊 وضعیت", "callback_data": "cmd:status"}],
            ]
        }

    async def _cmd_filters(self, chat_id: str) -> None:
        await self.send(chat_id, self._filters_text(chat_id), self._filters_keyboard())

    async def _toggle_filter(self, chat_id: str, name: str) -> None:
        if name == "derive":
            self.store.set("filters.skill_keywords", [])
            await self.send(chat_id, "♻️ کلیدواژه‌ها دوباره از پروفایل ساخته شد.")
        elif name in {"budget", "skill"}:
            key = "filters.require_budget" if name == "budget" else "filters.require_skill_match"
            stored = self.store.get(key)
            current = True if stored is None else bool(stored)
            self.store.set(key, not current)
            await self.send(
                chat_id,
                f"{'✅ روشن' if not current else '⬜️ خاموش'} شد — "
                + ("بودجه اجباری" if name == "budget" else "تطابق مهارت"),
            )
        else:
            await self.send(chat_id, "این گزینه را نمی‌شناسم.")
            return
        await self.send(chat_id, self._filters_text(chat_id), self._filters_keyboard())

    async def _cmd_check(self, chat_id: str) -> None:
        await self.send(chat_id, "🔐 دارم ورود به حساب سایت را بررسی می‌کنم…")
        check = await check_site(self.store, config_path=self.config_path, chat_id=chat_id)
        can_run = check.ok and (check.session_ok or check.method == "none")
        await self.send(chat_id, check.message(), self._run_keyboard() if can_run else None)

    @staticmethod
    def _run_keyboard() -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [{"text": "🚀 شروع فعالیت", "callback_data": "run:ask"}],
                [{"text": "⏸ توقف", "callback_data": "run:stop"}],
                [{"text": "📊 وضعیت", "callback_data": "cmd:status"}],
            ]
        }

    async def _cmd_sites(self, chat_id: str) -> None:
        ent = await self._entitlements(chat_id)
        rows = sites_overview(self.store, chat_id)
        selected = [row for row in rows if row["active"]]
        running = {row["site"] for row in selected[: ent.max_sites]}
        lines = [
            "<b>سایت‌های فریلنسری</b>",
            f"{ent.plan_badge} پلن «{escape(ent.plan_title)}» — تا <b>{ent.max_sites}</b> سایت همزمان "
            f"(الان {len(selected)} انتخاب شده)",
            "",
        ]
        for row in rows:
            if row["active"]:
                mark = (
                    "🟢"
                    if row["site"] in running and row["ready"]
                    else "⏳"
                    if row["site"] in running
                    else "⏸"
                )
            else:
                mark = "✅" if row["ready"] else "⚪️"
            note = ""
            if row["active"] and row["site"] in running:
                if row["ready"]:
                    note = "\n     <i>در حال استفاده</i>"
                elif not row.get("login_path_ready", True):
                    state = row.get("login_state", "unlearned")
                    if state in {"relearning", "paused"}:
                        note = "\n     <i>ورود سایت موقتاً متوقف است؛ تحلیل مسیر در انتظار تأیید — /market</i>"
                    else:
                        note = "\n     <i>مسیر ورود هنوز با موفقیت تأیید نشده — /market</i>"
                else:
                    note = "\n     <i>حساب این سایت وصل نیست — /market</i>"
            elif row["active"] and not row["ready"]:
                if row.get("login_state") == "manual_only":
                    note = "\n     <i>ورود این سایت دستی است؛ نشست همین سایت را با /market وصل کن</i>"
                elif not row.get("login_path_ready", True):
                    note = "\n     <i>مسیر ورود هنوز تأیید نشده؛ /market</i>"
                else:
                    note = "\n     <i>حساب همین سایت وصل یا تأیید نشده؛ /market</i>"
            elif row["active"]:
                note = "\n     <i>منتظر ظرفیت پلن — /plans</i>"
            lines.append(f"{mark} <b>{escape(row['label'])}</b>\n     {escape(row['summary'])}{note}")
        lines.append("")
        if ent.max_sites > 1:
            lines.append(
                "روی هر سایت بزن تا فعال یا غیرفعال شود (یا <code>/site ponisha</code>). سایت‌های فعال هم‌زمان کار می‌کنند."
            )
        else:
            lines.append(
                "پلن شما یک سایت فعال دارد؛ با زدن روی سایت دیگر، جایگزین می‌شود (یا <code>/site ponisha</code>). "
                "برای کار روی چند سایت: /plans"
            )
        keyboard = {
            "inline_keyboard": [
                [
                    {
                        "text": ("🟢 " if row["active"] else "") + row["label"].split(" (")[0],
                        "callback_data": f"site:{row['site']}",
                    }
                ]
                for row in rows
            ]
        }
        keyboard["inline_keyboard"].append([{"text": "➕ افزودن سایت جدید", "callback_data": "sites:add"}])
        try:
            from .site_registry import STAGE_TITLES, get_site_registry

            mine = [
                item
                for item in get_site_registry().list()
                if str(item.get("requested_by")) == str(chat_id) and item.get("status") != "approved"
            ]
        except Exception:
            mine = []
        if mine:
            lines.append("")
            lines.append("<b>درخواست‌های من</b>")
        for item in mine:
            title = STAGE_TITLES.get(str(item.get("status")), "")
            lines.append(f"{title} — {escape(str(item.get('name') or item.get('base_url') or 'سایت'))}")
        await self.send(chat_id, "\n".join(lines), keyboard)

    async def _cmd_site(self, chat_id: str, name: str) -> None:
        name = (name or "").strip()
        if not name:
            await self._cmd_sites(chat_id)
            return
        from .user_sites import registered_sites, toggle_user_site

        visible = registered_sites(chat_id=chat_id, store=self.store)
        if name.lower() not in visible:
            options = "، ".join(f"{site_label(item)} = {item}" for item in visible if item != "mock")
            await self.send(
                chat_id,
                f"⚠️ سایت «{escape(name)}» ثبت نشده است.\nسایت‌های موجود: {escape(options)}\n\n/sites",
            )
            return
        ent = await self._entitlements(chat_id)
        result = toggle_user_site(self.store, chat_id, name, ent)
        from .config import reset_secret_cache

        reset_secret_cache()
        label = site_label(result.site)
        if result.action == "refused_unavailable":
            await self.send(chat_id, "⚠️ این سایت هنوز برای کاربران فعال نیست.", self._home_keyboard())
            return
        if result.action == "refused_limit":
            await self.send(
                chat_id,
                f"⚠️ پلن «{escape(ent.plan_title)}» حداکثر {ent.max_sites} سایت همزمان را اجازه می‌دهد و همه‌اش پر است.\n"
                "یکی از سایت‌های فعال را غیرفعال کن (رویش بزن) تا «" + escape(label) + "» جایش بیاید، "
                "یا پلن را ارتقا بده.",
                {
                    "inline_keyboard": [
                        [{"text": "⬆️ ارتقای پلن", "callback_data": "cmd:plans"}],
                        [{"text": "🏠 همه سایت‌ها", "callback_data": "cmd:sites"}],
                    ]
                },
            )
            return
        if result.action == "refused_last":
            await self.send(
                chat_id,
                f"ℹ️ «{escape(label)}» تنها سایت فعال شماست و نمی‌شود غیرفعالش کرد؛ اول سایت دیگری را فعال کن.",
                {"inline_keyboard": [[{"text": "🏠 همه سایت‌ها", "callback_data": "cmd:sites"}]]},
            )
            return
        self._log(f"sites of {chat_id}: {result.sites} ({result.action} {result.site})")
        if result.action == "removed":
            await self.send(
                chat_id,
                f"⏸ «{escape(label)}» غیرفعال شد. سایت‌های فعال: "
                + "، ".join(escape(site_label(n)) for n in result.sites)
                + "\n(اگر رصد در حال اجراست، از دور بعد اعمال می‌شود.)",
                {"inline_keyboard": [[{"text": "🏠 همه سایت‌ها", "callback_data": "cmd:sites"}]]},
            )
            return

        from .credentials import site_credentials

        creds = site_credentials(result.site, self.store, chat_id=chat_id)
        hint = "برای وارد کردن حساب: /market"
        if creds.ready:
            hint = "حساب این سایت ثبت شده ✅ — /test برای بررسی، /preview برای نمونه"
        if not self.store.get("telegram.bot_token"):
            hint += "\n(توکن تلگرام هنوز در پنل ذخیره نشده است.)"
        head = (
            "✅ سایت فعال شد"
            if result.action == "switched" or len(result.sites) == 1
            else "✅ سایت به سایت‌های فعال اضافه شد"
        )
        await self.send(
            chat_id,
            f"{head}: <b>{escape(label)}</b>\n"
            f"سایت‌های فعال ({len(result.sites)} از {ent.max_sites}): "
            + "، ".join(escape(site_label(n)) for n in result.sites)
            + f"\n\n{escape(hint)}",
            {
                "inline_keyboard": [
                    [
                        {"text": "🔑 حساب سایت", "callback_data": "cmd:market"},
                        {"text": "🏠 همه سایت‌ها", "callback_data": "cmd:sites"},
                    ]
                ]
            },
        )

    # ── Per-user onboarding helpers ─────────────────────────────
    async def _enforce_onboarding(self, chat_id: str) -> None:
        """Gate dashboard until Step 1 (LLM verified) and Step 2 (Profile) pass."""
        prog = onboarding_progress(self.store, chat_id)
        if not prog["llm_done"]:
            await self._start_llm_onboarding(chat_id)
            return
        if not prog["profile_done"]:
            await self._start_profile_onboarding(chat_id)
            return
        # Both done — proceed to normal start
        await self._show_dashboard(chat_id)

    async def _start_llm_onboarding(self, chat_id: str) -> None:
        prog = onboarding_progress(self.store, chat_id)
        # If provider not chosen, start at provider selection
        # Build a focused flow: provider -> api_key -> model
        qs = user_llm_questions(self.store, chat_id)
        # If already has provider but not verified, skip provider question
        if prog["provider"] and prog["provider"] in [c.value for c in qs[0].choice_list(self.store)]:
            # Keep all 3; _advance will skip applicable? Provider already set still applicable
            # We keep full flow but user can re-pick via buttons
            pass
        await self.send(
            chat_id,
            "🔐 <b>مرحله ۱ از ۳ — اتصال هوش مصنوعی شخصی تو</b>\n"
            "برای اینکه پیشنهادها با <b>کلید خودت</b> ساخته شوند (ایزوله برای هر کاربر)، "
            "ابتدا سرویس و کلیدت را وصل کنیم. این کلید فقط برای تو ذخیره می‌شود.\n" + "—" * 12 + "\n"
            "❗ بدون این مرحله، هیچ جستجو یا پیشنهادی انجام نمی‌شود.",
        )
        await self._start_flow(chat_id, "user_llm", qs, mark_complete=False)

    async def _start_profile_onboarding(self, chat_id: str) -> None:
        # Reuse existing profile_questions but per-user variant if available
        # For per-user, we store under users.{chat}.profile.*
        # Use global profile_questions flow but intercept save to per-user via apply_answer key_fn
        # Simpler: show profile source intro then start flow
        from .bot_ui import profile_intro_text
        from .onboarding import profile_questions

        # Build per-user profile source question: need to map to per-user keys
        # We will use global profile_questions but apply_answer will handle per-user if we inject key_fn
        # Instead, construct per-user variant:
        def _make_per_user_profile_qs():
            base = profile_questions(self.store)
            from .onboarding import (
                PROFILE_SOURCE_VALUES,
                _profile_field,
                profile_url_help_for,
                profile_url_prompt_for,
            )
            from .per_user import get_user, user_key
            from .profile_store import PROFILE_FIELDS

            def _per_user_source(s: Any) -> str:
                """This chat's own profile source — never the shared store's."""
                value = str(get_user(s, chat_id, "profile.source") or "").strip().lower()
                if value in PROFILE_SOURCE_VALUES:
                    return value
                if any(get_user(s, chat_id, f"profile.{name}") for name in PROFILE_FIELDS):
                    return "manual"
                return ""

            new_qs = []
            for q in base:
                if q.key.startswith("profile."):
                    orig_key = q.key
                    orig_when = q.when

                    # Make when per-user aware: only this chat's own answers
                    # decide which profile questions apply — never the shared
                    # profile another user may have left behind.
                    def _make_when(orig, ok=orig_key):
                        if orig is None:
                            return None

                        def _wrapped(s, ok=ok):
                            src = _per_user_source(s)
                            if ok == "profile.source":
                                return True
                            if ok == "profile.resume_path":
                                return src == "resume"
                            if ok == "profile.source_url":
                                return src in {"github", "portfolio"}
                            if ok in {
                                "profile.first_name",
                                "profile.full_name",
                                "profile.role",
                                "profile.years_experience",
                                "profile.stack",
                                "profile.highlights",
                                "profile.portfolio_url",
                                "profile.signature",
                            }:
                                return src == "manual"
                            try:
                                return orig(s)
                            except Exception:
                                return True

                        return _wrapped

                    # Defaults, prompts and help come from this user's own
                    # stored answers, else from empty (never-personal) blanks.
                    def _make_default(orig, ok=orig_key):
                        if orig is None:
                            return None

                        def _wrapped(s, ok=ok):
                            value = get_user(s, chat_id, ok)
                            if value not in (None, "", []):
                                return value
                            if ok == "profile.source":
                                return _per_user_source(s) or "resume"
                            if ok == "profile.source_url":
                                return None
                            return _profile_field(ok.split(".", 1)[1])

                        return _wrapped

                    def _make_prompt(orig, ok=orig_key):
                        if orig is None:
                            return None

                        def _wrapped(s, ok=ok):
                            if ok == "profile.source_url":
                                return profile_url_prompt_for(_per_user_source(s) or "resume")
                            return orig(s)

                        return _wrapped

                    def _make_help(orig, ok=orig_key):
                        if orig is None:
                            return None

                        def _wrapped(s, ok=ok):
                            if ok == "profile.source_url":
                                return profile_url_help_for(_per_user_source(s) or "resume")
                            return orig(s)

                        return _wrapped

                    new_when = _make_when(orig_when) if orig_key != "profile.source" else None
                    new_q = Question(
                        key=q.key,
                        prompt=q.prompt,
                        kind=q.kind,
                        stage=q.stage,
                        choices=list(q.choices),
                        default=q.default,
                        help=q.help,
                        optional=q.optional,
                        allow_custom=q.allow_custom,
                        when=new_when,
                        validator=q.validator,
                        dynamic_prompt=_make_prompt(q.dynamic_prompt),
                        dynamic_help=_make_help(q.dynamic_help),
                        dynamic_default=_make_default(q.dynamic_default),
                        dynamic_choices=q.dynamic_choices,
                        key_fn=lambda s, ok=orig_key: user_key(chat_id, ok),
                    )
                    new_qs.append(new_q)
                else:
                    new_qs.append(q)
            return new_qs

        qs = _make_per_user_profile_qs()
        await self.send(chat_id, profile_intro_text(step="۱/۲", stage="پروفایل و نمونه‌کار"))
        await self._start_flow(chat_id, "user_profile", qs, mark_complete=False)

    async def _show_dashboard(self, chat_id: str) -> None:
        try:
            from .bot_ui import main_menu_keyboard, main_menu_text
            from .db import Database
            from .per_user import user_status_text
            from .subscriptions.manager import SubscriptionManager
            from .subscriptions.zarinpal import ZarinpalConfig

            db = Database(str(self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3"))
            await db.init()
            async with db.session_factory() as s:
                mgr = SubscriptionManager(
                    s,
                    zarinpal_config=ZarinpalConfig(
                        merchant_id=str(self.store.get("zarinpal.merchant_id") or "")
                    ),
                )
                _, plan = await mgr.effective_plan(chat_id)
                plan_title = plan.title
            await db.dispose()
            # Strictly per-user: no global fallback
            first = (
                str(
                    self.store.get(f"users.{chat_id}.profile.first_name")
                    or self.store.get(f"users.{chat_id}.profile.full_name")
                    or ""
                ).split()[0]
                if self.store.get(f"users.{chat_id}.profile.full_name")
                else None
            )
            await self.send(
                chat_id,
                main_menu_text(first_name=first, plan_title=plan_title)
                + "\n\n"
                + user_status_text(self.store, chat_id),
                main_menu_keyboard(),
            )
        except Exception:
            from .per_user import user_status_text as _ust

            try:
                await self.send(
                    chat_id, _ust(self.store, chat_id) + "\n\n" + self._menu_hint(), self._menu_keyboard()
                )
            except Exception:
                await self.send(chat_id, self._menu_hint(), self._menu_keyboard())

    async def _cmd_start_old(self, chat_id: str) -> None:
        save_chat_id(self.store, chat_id)
        try:
            await self._ensure_account(chat_id)
        except Exception:
            pass
        # ── New gated onboarding: LLM (verified) -> Profile -> dashboard ──
        if is_onboarding_blocked(self.store, chat_id):
            await self._enforce_onboarding(chat_id)
            return
        # fallback to legacy global readiness check for old installs
        state = readiness(self.store)
        if not state["setup_completed"] or missing_steps(
            self.store, chat_id=chat_id, include_recommended=False
        ):
            # If per-user done but global missing, skip legacy setup and show dashboard
            if is_llm_onboarding_done(self.store, chat_id) and is_profile_onboarding_done(
                self.store, chat_id
            ):
                await self._show_dashboard(chat_id)
                return
            await self.send(
                chat_id,
                "✨ <b>به BidPilot خوش آمدی 👋</b>\n"
                "<i>دستیار هوشمند پیشنهاددهی — بدون .env، همه در تلگرام</i>\n"
                "─" * 28 + "\n"
                "بیا در چند سؤال همه‌چیز را تنظیم کنیم — حساب شخصی تو ساخته می‌شود و سقف‌هات فعال می‌شود.\n"
                "هر وقت خواستی با /cancel متوقف شوی.",
            )
            await self._start_flow(chat_id, "setup", all_questions(self.store), mark_complete=True)
            return
        # Premium welcome with professional menu
        try:
            from .bot_ui import main_menu_keyboard, main_menu_text

            # try to resolve user's plan title
            plan_title = None
            try:
                from .db import Database
                from .subscriptions.manager import SubscriptionManager
                from .subscriptions.zarinpal import ZarinpalConfig

                db = Database(
                    str(self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3")
                )
                await db.init()
                async with db.session_factory() as s:
                    mgr = SubscriptionManager(
                        s,
                        zarinpal_config=ZarinpalConfig(
                            merchant_id=str(self.store.get("zarinpal.merchant_id") or "")
                        ),
                    )
                    _, plan = await mgr.effective_plan(chat_id)
                    plan_title = plan.title
                await db.dispose()
            except Exception:
                pass
            first = (
                str(
                    self.store.get("profile.first_name") or self.store.get("profile.full_name") or ""
                ).split()[0]
                if self.store.get("profile.full_name")
                else None
            )
            await self.send(
                chat_id,
                main_menu_text(first_name=first, plan_title=plan_title) + "\n\n" + status_text(self.store),
                main_menu_keyboard(),
            )
            return
        except Exception:
            await self.send(
                chat_id, status_text(self.store) + "\n\n" + self._menu_hint(), self._menu_keyboard()
            )

    async def _cmd_status(self, chat_id: str) -> None:
        text = status_text(self.store, chat_id=chat_id)
        rows = sites_overview(self.store, chat_id)
        sites = "\n".join(
            f"{'🟢' if row['active'] else ('✅' if row['ready'] else '⚪️')} "
            f"{escape(row['label'])}" + (" (فعال)" if row["active"] else "")
            for row in rows
        )
        text += f"\n\n<b>سایت‌ها</b>\n{sites}"
        text += "\n\n" + self._runner(chat_id).status_text()
        steps = missing_steps(self.store, chat_id=chat_id)
        if steps:
            text += "\n\n<b>باقی‌مانده:</b>\n" + "\n".join(f"• {escape(s)}" for s in steps)
        text += "\n\n" + tone_summary(self.store)

        from .network import proxy_from_store

        proxy = proxy_from_store(self.store)
        text += "\n🔌 پروکسی: " + (f"<code>{escape(proxy)}</code>" if proxy else "تنظیم نشده (مستقیم)")
        if self._last_send_error:
            text += (
                "\n⚠️ آخرین ارسال به تلگرام ناموفق بود ("
                + escape(self._last_send_error[:120])
                + ") — VPN/پروکسی را بررسی کن: /proxy"
            )

        from .runtime_info import install_info

        info = install_info()
        text += "\n" + info.status_line()
        if info.warning():
            text += "\n⚠️ " + escape(info.warning()) + f"\n<code>{escape(info.fix_command())}</code>"
        # Admin entry — only for owner
        from .admin import is_admin

        kb = self._menu_keyboard()
        if is_admin(chat_id, self.store):
            # inject admin button into keyboard
            try:
                kb["inline_keyboard"].insert(
                    0, [{"text": "🔐 پنل ادمین — مدیریت کامل", "callback_data": "admin:main"}]
                )
            except Exception:
                pass
            text += "\n\n<i>🔐 شما ادمین هستید — <code>/admin</code> برای پنل کامل.</i>"
        await self.send(chat_id, text, kb)

    # ── Admin Panel (owner only) ─────────────────────────────────────
    def _require_admin(self, chat_id: str) -> bool:
        from .admin import is_admin

        return is_admin(chat_id, self.store)

    async def _admin_stats(self) -> dict[str, Any]:
        stats: dict[str, Any] = {}
        try:
            from .db import Database

            db = Database(str(self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3"))
            await db.init()
            async with db.session_factory() as s:
                from sqlalchemy import func, select

                from .db import BidRow
                from .subscriptions.models import PaymentRow, ReferralRow, UserAccountRow

                # users
                stats["users_total"] = (
                    await s.execute(select(func.count()).select_from(UserAccountRow))
                ).scalar() or 0
                stats["users_active_7d"] = (
                    await s.execute(
                        select(func.count())
                        .select_from(UserAccountRow)
                        .where(UserAccountRow.updated_at >= datetime.now(timezone.utc) - timedelta(days=7))
                    )
                ).scalar() or 0
                # subs active (plan != free and not expired)
                stats["subs_active"] = (
                    await s.execute(
                        select(func.count())
                        .select_from(UserAccountRow)
                        .where(UserAccountRow.plan_id != "free")
                    )
                ).scalar() or 0
                # revenue
                rev = (
                    await s.execute(
                        select(func.coalesce(func.sum(PaymentRow.amount_toman), 0)).where(
                            PaymentRow.status == "verified"
                        )
                    )
                ).scalar() or 0
                stats["revenue_total"] = f"{int(rev):,} تومان".replace(",", "٬")
                stats["payments_ok"] = (
                    await s.execute(
                        select(func.count()).select_from(PaymentRow).where(PaymentRow.status == "verified")
                    )
                ).scalar() or 0
                stats["referrals_ok"] = (
                    await s.execute(
                        select(func.count())
                        .select_from(ReferralRow)
                        .where(ReferralRow.status.in_(["qualified", "purchased"]))
                    )
                ).scalar() or 0
                stats["bids_submitted"] = (
                    await s.execute(
                        select(func.count()).select_from(BidRow).where(BidRow.status == "submitted")
                    )
                ).scalar() or 0
                # 7/30d revenue
                for days, key in [(1, "revenue_today"), (7, "revenue_7d"), (30, "revenue_30d")]:
                    since = datetime.now(timezone.utc) - timedelta(days=days)
                    r = (
                        await s.execute(
                            select(func.coalesce(func.sum(PaymentRow.amount_toman), 0)).where(
                                PaymentRow.status == "verified", PaymentRow.verified_at >= since
                            )
                        )
                    ).scalar() or 0
                    stats[key] = f"{int(r):,} تومان".replace(",", "٬")
            await db.dispose()
        except Exception as e:
            log.error(
                "Admin stats unavailable error_type=%s",
                type(e).__name__,
                exc_info=log.isEnabledFor(logging.DEBUG),
            )
            stats["error"] = "unavailable"
        return stats

    async def _handle_admin_callback(self, chat_id: str, data: str) -> None:
        try:
            self._log_event(
                "INFO", "admin", f"admin callback {data[:100]}", chat_id=str(chat_id), data=data[:300]
            )
        except Exception:
            pass
        if not self._require_admin(chat_id):
            try:
                self._log_event(
                    "WARNING", "admin", "admin access denied", chat_id=str(chat_id), data=data[:100]
                )
            except Exception:
                pass
            await self.send(chat_id, "⛔ این بخش فقط برای ادمین (7806301378) است.")
            return
        # Routing
        try:
            from sqlalchemy import func, select

            from . import admin as admin_ui
            from .db import Database
            from .subscriptions.models import ReferralRow, UserAccountRow
        except Exception as e:
            await self._send_operation_unavailable(chat_id, "admin_panel_import", e)
            return

        cmd = data[len("admin:") :]
        # Main
        if cmd == "main":
            stats = await self._admin_stats()
            await self.send(chat_id, admin_ui.admin_main_text(stats), admin_ui.admin_main_keyboard())
            return
        if cmd == "users" or cmd.startswith("users:"):
            parts = cmd.split(":")
            page = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 1
            if cmd == "users:search":
                await self.send(
                    chat_id,
                    "🔍 برای جستجو: <code>/admin_search 78063</code> یا <code>/admin_set user:7806301378 plan elite</code>\nبرای دیدن جزئیات، شناسه را بفرست: <code>/admin_user 8697160216</code>",
                )
                return
            # fetch page
            try:
                db = Database(
                    str(self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3")
                )
                await db.init()
                async with db.session_factory() as s:
                    total = (await s.execute(select(func.count()).select_from(UserAccountRow))).scalar() or 0
                    limit = 6
                    offset = (page - 1) * limit
                    rows_q = await s.execute(
                        select(UserAccountRow).order_by(UserAccountRow.id.desc()).limit(limit).offset(offset)
                    )
                    rows = rows_q.scalars().all()
                    ui_rows = []
                    for r in rows:
                        exp = r.plan_expires_at.strftime("%Y-%m-%d") if r.plan_expires_at else "—"
                        ui_rows.append(
                            {
                                "chat_id": r.telegram_chat_id,
                                "username": r.telegram_username,
                                "plan_id": r.plan_id,
                                "expires": exp,
                                "is_active": r.is_active,
                                "referral_code": r.referral_code,
                                "referred_by": r.referred_by,
                            }
                        )
                    has_more = offset + limit < total
                    await self.send(
                        chat_id,
                        admin_ui.users_text(ui_rows, total, page),
                        admin_ui.users_keyboard(ui_rows, page, has_more),
                    )
                await db.dispose()
            except Exception as e:
                await self._send_operation_unavailable(chat_id, "admin_list_users", e)
            return
        if cmd.startswith("user:"):
            # admin:user:chat_id  or admin:user:plan:chat_id etc
            parts = cmd.split(":")
            # actions with 3 parts: user:action:chat_id
            if len(parts) == 3 and parts[1] in {"plan", "extend", "toggle", "delete", "bonus"}:
                action, target = parts[1], parts[2]
                if action == "plan":
                    await self.send(
                        chat_id,
                        f"برای تغییر پلن کاربر <code>{escape(target)}</code>:\n<code>/admin_set user:{target} plan elite</code> یا free/starter/pro\nمثال: <code>/admin_set user:{target} plan pro</code>",
                    )
                    return
                if action == "extend":
                    await self.send(
                        chat_id,
                        f"تمدید برای <code>{escape(target)}</code>:\n<code>/admin_set user:{target} extend 30</code> → ۳۰ روز\n<code>/admin_set user:{target} extend_bonus 7 starter</code>",
                    )
                    return
                if action == "toggle":
                    try:
                        db = Database(
                            str(self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3")
                        )
                        await db.init()
                        async with db.session_factory() as s:
                            row = (
                                await s.execute(
                                    select(UserAccountRow).where(
                                        UserAccountRow.telegram_chat_id == str(target)
                                    )
                                )
                            ).scalar_one_or_none()
                            if row:
                                row.is_active = not row.is_active
                                await s.commit()
                                await self.send(
                                    chat_id,
                                    f"{'✅ فعال شد' if row.is_active else '🚫 مسدود شد'}: {escape(target)}",
                                )
                            else:
                                await self.send(chat_id, "کاربر یافت نشد.")
                        await db.dispose()
                    except Exception as e:
                        await self._send_operation_unavailable(chat_id, "admin_toggle_user", e)
                    return
                if action == "delete":
                    await self.send(
                        chat_id,
                        f"⚠️ حذف کاربر <code>{escape(target)}</code> قطعی است:\n<code>/admin_set user:{target} delete yes</code>",
                    )
                    return
                if action == "bonus":
                    await self.send(
                        chat_id, f"هدیه روز: <code>/admin_set user:{target} bonus 7 pro</code> → ۷ روز حرفه‌ای"
                    )
                    return
            # view user detail: admin:user:CHATID
            if len(parts) == 2:
                target = parts[1]
                try:
                    db = Database(
                        str(self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3")
                    )
                    await db.init()
                    async with db.session_factory() as s:
                        row = (
                            await s.execute(
                                select(UserAccountRow).where(UserAccountRow.telegram_chat_id == str(target))
                            )
                        ).scalar_one_or_none()
                        if not row:
                            await self.send(chat_id, "کاربر یافت نشد.")
                        else:
                            u = {
                                "chat_id": row.telegram_chat_id,
                                "username": row.telegram_username,
                                "first_name": row.telegram_first_name,
                                "plan_id": row.plan_id,
                                "is_active": row.is_active,
                                "started": row.plan_started_at.strftime("%Y-%m-%d %H:%M")
                                if row.plan_started_at
                                else None,
                                "expires": row.plan_expires_at.strftime("%Y-%m-%d %H:%M")
                                if row.plan_expires_at
                                else None,
                                "referral_code": row.referral_code,
                                "referred_by": row.referred_by,
                                "total_bids": row.total_bids,
                                "successful_bids": row.successful_bids,
                                "created": row.created_at.strftime("%Y-%m-%d") if row.created_at else None,
                            }
                            await self.send(
                                chat_id, admin_ui.user_detail_text(u), admin_ui.user_detail_keyboard(target)
                            )
                    await db.dispose()
                except Exception as e:
                    await self._send_operation_unavailable(chat_id, "admin_user_detail", e)
                return
        if cmd == "plans" or cmd.startswith("plan:"):
            # plan list or single plan actions
            if cmd == "plans":
                from .subscriptions.plans import all_plans as _all

                plans = [
                    {
                        "id": p.id,
                        "title": p.title,
                        "tagline": p.tagline,
                        "price_toman": p.price_toman,
                        "period_days": p.period_days,
                        "badge": p.badge,
                        "limits": p.limits.__dict__,
                        "features": p.features,
                    }
                    for p in _all()
                ]
                overrides = {
                    k.replace("admin.plans.", ""): self.store.get(k)
                    for k in [f"admin.plans.{p['id']}.price_toman" for p in plans]
                    if self.store.get(k) is not None
                }
                # also collect limit overrides
                for p in plans:
                    for f in [
                        "max_bids_per_hour",
                        "max_bids_per_day",
                        "max_bids_per_month",
                        "min_seconds_between_bids",
                        "max_active_sites",
                        "max_projects_per_poll",
                    ]:
                        v = self.store.get(f"admin.plans.{p['id']}.limits.{f}")
                        if v is not None:
                            overrides.setdefault(f"{p['id']}_limits", {})[f] = v
                await self.send(
                    chat_id, admin_ui.plans_admin_text(plans, overrides), admin_ui.plans_admin_keyboard(plans)
                )
                return
            # single plan view / actions
            parts = cmd.split(":")
            if len(parts) == 2:
                pid = parts[1]
                if pid == "new":
                    await self.send(
                        chat_id,
                        'پلن سفارشی: <code>/admin_set plan:custom price 450000</code> سپس <code>/admin_set plan:custom title "پلن ویژه"</code>',
                    )
                    return
                from .subscriptions.plans import get_plan

                try:
                    p = get_plan(pid)
                    plan_dict = {
                        "id": p.id,
                        "title": p.title,
                        "tagline": p.tagline,
                        "price_toman": p.price_toman,
                        "period_days": p.period_days,
                        "badge": p.badge,
                        "limits": p.limits.__dict__,
                        "features": p.features,
                    }
                    ov = {}
                    # gather overrides for this plan
                    for k in [f"admin.plans.{pid}.price_toman", f"admin.plans.{pid}.period_days"]:
                        v = self.store.get(k)
                        if v is not None:
                            ov[pid] = ov.get(pid, {})
                            ov[pid][k.split(".")[-1]] = v
                    for f in [
                        "max_bids_per_hour",
                        "max_bids_per_day",
                        "max_bids_per_month",
                        "min_seconds_between_bids",
                        "max_active_sites",
                        "max_projects_per_poll",
                    ]:
                        v = self.store.get(f"admin.plans.{pid}.limits.{f}")
                        if v is not None:
                            ov.setdefault(f"{pid}_limits", {})[f] = v
                    await self.send(
                        chat_id, admin_ui.single_plan_text(plan_dict, ov), admin_ui.single_plan_keyboard(pid)
                    )
                except Exception as e:
                    await self._send_operation_unavailable(chat_id, "admin_plan_view", e)
                return
            if len(parts) == 3:
                _, field, pid = parts
                if field == "price":
                    self.store.set(f"admin.pending_input:{chat_id}", f"admin.plans.{pid}.price_toman")
                    await self.send(
                        chat_id,
                        f"💰 قیمت جدید برای <b>{esc(pid)}</b> را بفرست (عدد به تومان):\nمثلا <code>350000</code>\nلغو: /cancel\nیا دستی: <code>/admin_set plan:{pid} price 350000</code>",
                    )
                    return
                if field == "period":
                    self.store.set(f"admin.pending_input:{chat_id}", f"admin.plans.{pid}.period_days")
                    await self.send(
                        chat_id,
                        f"📅 دوره جدید برای <b>{esc(pid)}</b> (روز) را بفرست:\nمثلا <code>30</code>\nلغو: /cancel\nیا دستی: <code>/admin_set plan:{pid} period 30</code>",
                    )
                    return
                if field == "limits":
                    await self.send(
                        chat_id,
                        f"سقف‌ها برای <b>{esc(pid)}</b> — یکی را انتخاب کن یا دستی بفرست:\n<code>/admin_set plan:{pid} limits max_bids_per_hour 20</code>\n<code>/admin_set plan:{pid} limits max_bids_per_day 100</code>\nبرای تغییر سریع، فقط عدد را بفرست و من از تو می‌پرسم کدام سقف.",
                        {
                            "inline_keyboard": [
                                [
                                    {
                                        "text": "⚡ در ساعت",
                                        "callback_data": f"admin:plan:limit:max_bids_per_hour:{pid}",
                                    },
                                    {
                                        "text": "📅 در روز",
                                        "callback_data": f"admin:plan:limit:max_bids_per_day:{pid}",
                                    },
                                ],
                                [
                                    {
                                        "text": "📆 در ماه",
                                        "callback_data": f"admin:plan:limit:max_bids_per_month:{pid}",
                                    },
                                    {
                                        "text": "⏱ تاخیر",
                                        "callback_data": f"admin:plan:limit:min_seconds_between_bids:{pid}",
                                    },
                                ],
                                [
                                    {
                                        "text": "🌐 سایت همزمان",
                                        "callback_data": f"admin:plan:limit:max_active_sites:{pid}",
                                    },
                                    {
                                        "text": "🔎 پروژه در هر دور",
                                        "callback_data": f"admin:plan:limit:max_projects_per_poll:{pid}",
                                    },
                                ],
                                [{"text": "◀️ بازگشت", "callback_data": f"admin:plan:{pid}"}],
                            ]
                        },
                    )
                    return
                if field == "limit":
                    # 4-part: admin:plan:limit:max_bids_per_hour:starter -> handled here
                    full_parts = cmd.split(":")
                    if len(full_parts) == 4:
                        _, _, limit_field, target_pid = full_parts
                        self.store.set(
                            f"admin.pending_input:{chat_id}", f"admin.plans.{target_pid}.limits.{limit_field}"
                        )
                        await self.send(
                            chat_id,
                            f"مقدار جدید برای <b>{esc(limit_field)}</b> در پلن <b>{esc(target_pid)}</b> را بفرست (عدد):\nلغو: /cancel",
                        )
                        return
                if field == "recommend":
                    cur = self.store.get(f"admin.plans.{pid}.recommended")
                    new = not bool(cur) if cur is not None else True
                    # simplified: store flag
                    self.store.set(f"admin.plans.{pid}.recommended", new)
                    self._log_admin_action(chat_id, "plan:recommend", plan=pid, recommended=str(new))
                    await self.send(
                        chat_id, f"{'⭐ پیشنهاد ویژه شد' if new else 'حذف از پیشنهاد ویژه'}: {esc(pid)}"
                    )
                    return
            if len(parts) == 4 and parts[1] == "limit":
                # admin:plan:limit:max_bids_per_hour:starter
                _, _, limit_field, target_pid = parts
                self.store.set(
                    f"admin.pending_input:{chat_id}", f"admin.plans.{target_pid}.limits.{limit_field}"
                )
                await self.send(
                    chat_id,
                    f"مقدار جدید برای <b>{esc(limit_field)}</b> در پلن <b>{esc(target_pid)}</b> را بفرست (عدد):\nلغو: /cancel",
                )
                return
        if cmd == "revenue":
            await self.send(chat_id, admin_ui.revenue_text(self.store), admin_ui.revenue_keyboard())
            return
        if cmd.startswith("rev:"):
            sub = cmd.split(":")[1]
            if sub == "ratio":
                await self.send(
                    chat_id,
                    "نسبت داخل بازه (۰٫۱ تا ۱٫۰) یا درصد تخفیف بودجه ثابت:\n<code>/admin_set pricing.ratio 0.5</code> یا <code>/admin_set pricing.bid_percent 60</code>",
                )
                return
            if sub == "strategy":
                await self.send(
                    chat_id,
                    "استراتژی: <code>/admin_set pricing.strategy midpoint_round</code>\nگزینه‌ها: midpoint_round / aggressive_low / premium_high / fixed",
                )
                return
            if sub == "commission":
                await self.send(
                    chat_id, "کمیسیون پلتفرم ٪: <code>/admin_set admin.revenue.commission_percent 10</code>"
                )
                return
            if sub == "promo":
                await self.send(
                    chat_id,
                    "کد تخفیف: <code>/admin_set admin.promo.active_code WELCOME10</code> و درصد: <code>/admin_set admin.promo.discount_percent 10</code>",
                )
                return
        if cmd == "gateways":
            await self.send(chat_id, admin_ui.gateways_text(self.store), admin_ui.gateways_keyboard())
            return
        if cmd.startswith("gw:"):
            gid = cmd.split(":")[1]
            await self.send(
                chat_id,
                f"مرچنت {esc(gid)}:\n<code>/admin_set payments.{gid}.merchant_id YOUR_MERCHANT</code>\nسندباکس: <code>/admin_set payments.{gid}.sandbox 1</code>",
            )
            return
        if cmd == "referrals":
            # stats
            try:
                db = Database(
                    str(self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3")
                )
                await db.init()
                async with db.session_factory() as s:
                    total = (await s.execute(select(func.count()).select_from(ReferralRow))).scalar() or 0
                    qual = (
                        await s.execute(
                            select(func.count())
                            .select_from(ReferralRow)
                            .where(ReferralRow.status.in_(["qualified", "purchased"]))
                        )
                    ).scalar() or 0
                    purch = (
                        await s.execute(
                            select(func.count())
                            .select_from(ReferralRow)
                            .where(ReferralRow.status == "purchased")
                        )
                    ).scalar() or 0
                    stats = {"total": total, "qualified": qual, "purchased": purch}
                await db.dispose()
            except Exception:
                stats = {}
            await self.send(
                chat_id, admin_ui.referrals_text(self.store, stats), admin_ui.referrals_keyboard()
            )
            return
        if cmd.startswith("ref:"):
            sub = cmd.split(":")[1]
            if sub == "milestones":
                await self.send(
                    chat_id,
                    'میل‌استون‌ها JSON:\n<code>/admin_set admin.referrals.milestones [{"count":3,"days":7,"plan":"starter"}]</code>',
                )
                return
            if sub == "bonus":
                await self.send(
                    chat_id, "پاداش خرید معرف: <code>/admin_set admin.referrals.purchase_bonus_days 7</code>"
                )
                return
            if sub == "list":
                try:
                    db = Database(
                        str(self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3")
                    )
                    await db.init()
                    async with db.session_factory() as s:
                        rows = (
                            (await s.execute(select(ReferralRow).order_by(ReferralRow.id.desc()).limit(8)))
                            .scalars()
                            .all()
                        )
                        txt = "<b>آخرین دعوت‌ها</b>\n" + hr() + "\n" if rows else "هنوز دعوتی نیست."
                        for r in rows:
                            txt += f"<code>{esc(r.inviter_chat_id)}</code> → <code>{esc(r.invitee_chat_id)}</code> · {esc(r.status)}\n"
                        await self.send(chat_id, txt)
                    await db.dispose()
                except Exception as e:
                    await self._send_operation_unavailable(chat_id, "admin_referrals", e)
                return
        if cmd == "reports":
            stats = await self._admin_stats()
            # enrich
            total_users = stats.get("users_total", 0)
            subs = stats.get("subs_active", 0)
            conv = (
                f"{(int(subs) / max(int(total_users), 1) * 100):.1f}٪" if str(total_users).isdigit() else "—"
            )
            stats["conversion_rate"] = conv
            await self.send(chat_id, admin_ui.reports_text(stats), admin_ui.reports_keyboard())
            return
        if cmd.startswith("reports:"):
            sub = cmd.split(":")[1]
            if sub == "csv":
                which = cmd.split(":")[2] if ":" in cmd[8:] else "users"
                await self.send(
                    chat_id,
                    f'در حال تولید CSV <b>{esc(which)}</b>...\nبرای دانلود دستی: روی سرور <code>sqlite3 data/bidpilot.sqlite3 "SELECT * FROM user_accounts;" > export.csv</code>',
                )
                return
            if sub == "chart":
                await self.send(
                    chat_id,
                    "نمودار ۷روزه (درآمد/ثبت‌نام) بزودی — فعلاً از <b>Reports</b> بخش درآمد روزانه را ببینید.",
                )
                return
        if cmd == "system":
            await self.send(chat_id, admin_ui.system_text(self.store), admin_ui.system_keyboard())
            return
        if cmd.startswith("sys:"):
            sub = cmd.split(":")[1]
            if sub == "poll":
                await self.send(
                    chat_id,
                    "پولینگ: <code>/admin_set runtime.poll_interval_seconds 120</code> و جیتر <code>/admin_set runtime.jitter_seconds 30</code>",
                )
                return
            if sub == "mode":
                cur = self.store.get("runtime.submit_mode") or "dry_run"
                nxt = "live" if cur == "dry_run" else "dry_run"
                self.store.set("runtime.submit_mode", nxt)
                self._log_admin_action(chat_id, "sys:mode", old=cur, new=nxt)
                await self.send(chat_id, f"حالت ارسال → <b>{esc(nxt)}</b>")
                return
            if sub == "llm":
                await self.send(
                    chat_id,
                    "LLM: <code>/admin_set llm.provider groq</code> و مدل <code>/admin_set llm.model openai/gpt-oss-120b</code>",
                )
                return
            if sub == "proxy":
                await self.send(
                    chat_id,
                    "پروکسی: <code>/admin_set network.proxy http://127.0.0.1:10809</code> یا <code>off</code>",
                )
                return
            if sub == "filters":
                await self.send(
                    chat_id,
                    "فیلترها: <code>/admin_set filters.require_budget true</code> / <code>filters.require_skill_match</code>",
                )
                return
            if sub == "site":
                await self.send(
                    chat_id,
                    "سایت فعال: <code>/admin_set marketplace.name parscoders</code> (یا ponisha/karlancer)",
                )
                return
            if sub == "maintenance":
                cur = self.store.get_bool("admin.maintenance")
                self.store.set("admin.maintenance", not cur)
                self._log_admin_action(chat_id, "sys:maintenance", old=str(cur), new=str(not cur))
                await self.send(
                    chat_id,
                    f"حالت نگهداری: {'🔴 روشن — کاربران عادی بلاک می‌شوند' if not cur else '🟢 خاموش'}",
                )
                return
        if cmd == "advanced":
            await self.send(chat_id, admin_ui.advanced_text(self.store), admin_ui.advanced_keyboard())
            return
        if cmd.startswith("adv:"):
            sub = cmd.split(":")[1]
            if sub == "logs":
                # Redirect to new professional logs center
                try:
                    self._refresh_logging()
                except Exception:
                    pass
                await self.send(chat_id, admin_ui.logs_text(self.store), admin_ui.logs_keyboard(self.store))
                return
            if sub == "cleanup":
                await self.send(
                    chat_id,
                    "پاکسازی: <code>/admin_set admin.adv.cleanup yes</code> (فعلاً دستی روی سرور انجام می‌شود)",
                )
                return
            if sub == "addadmin":
                await self.send(
                    chat_id, "افزودن ادمین دوم: <code>/admin_set admin.extra_ids 123456,789012</code>"
                )
                return
        if cmd == "broadcast":
            await self.send(
                chat_id,
                "📢 پیام همگانی: <code>/broadcast سلام — آپدیت جدید ...</code>\nهمه کاربران فعال پیام را دریافت می‌کنند.",
            )
            return
        if cmd.startswith("broadcast:"):
            # admin:broadcast:confirm:123
            if "confirm" in cmd:
                pending = self.store.get("admin.pending_broadcast")
                if not pending:
                    await self.send(chat_id, "پیام همگانی یافت نشد — دوباره <code>/broadcast</code> بفرست.")
                    return
                # send to all users
                from sqlalchemy import select

                from .db import Database
                from .subscriptions.models import UserAccountRow

                await self.send(
                    chat_id, f"⏳ در حال ارسال به همه کاربران... \n<code>{esc(str(pending)[:200])}...</code>"
                )
                db = Database(
                    str(self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3")
                )
                await db.init()
                count = 0
                async with db.session_factory() as s:
                    rows = (await s.execute(select(UserAccountRow.telegram_chat_id))).scalars().all()
                    for uid in rows:
                        try:
                            await self.send(
                                str(uid), f"📢 <b>پیام از تیم BidPilot</b>\n{hr()}\n{esc(str(pending))}"
                            )
                            count += 1
                            await asyncio.sleep(0.05)
                        except Exception:
                            pass
                await db.dispose()
                self.store.delete("admin.pending_broadcast")
                await self.send(chat_id, f"✅ پیام همگانی به {count} کاربر ارسال شد.")
                return
        if cmd == "logs" or cmd.startswith("logs:"):
            # ── Professional logging center ──
            if cmd == "logs":
                try:
                    self._refresh_logging()
                except Exception:
                    pass
                await self.send(chat_id, admin_ui.logs_text(self.store), admin_ui.logs_keyboard(self.store))
                return
            if cmd == "logs:toggle":
                try:
                    from .logging_utils import get_logging_level, is_logging_enabled, set_logging_enabled

                    cur = is_logging_enabled(self.store)
                    set_logging_enabled(self.store, not cur)
                    self._refresh_logging()
                    purge_note = ""
                    if cur:  # just switched OFF -> say what was cleaned
                        from .logging_utils import LAST_PURGE

                        purge_note = f"\n🧹 {LAST_PURGE['removed']} فایل لاگ/دیباگ پاک شد."
                        if LAST_PURGE["locked"]:
                            purge_note += f" ⚠️ {LAST_PURGE['locked']} فایل را سیستم‌عامل قفل کرده بود (محتوایش خالی شد؛ با خاموش/روشن‌کردن ربات پاک می‌شود)."
                    await self.send(
                        chat_id,
                        f"{'🟢 لاگ فعال شد' if not cur else '🔴 لاگ غیرفعال شد'} — سطح: <code>{escape(get_logging_level(self.store))}</code>\n<i>از این لحظه همه جزئیات {'ثبت می‌شود' if not cur else 'دیگر ثبت نمی‌شود'}.</i>{purge_note}",
                    )
                    await self.send(
                        chat_id, admin_ui.logs_text(self.store), admin_ui.logs_keyboard(self.store)
                    )
                    self._log_admin_action(chat_id, "logs:toggle", enabled=str(not cur))
                except Exception as e:
                    await self._send_operation_unavailable(chat_id, "admin_logs_toggle", e)
                return
            if cmd.startswith("logs:level:"):
                try:
                    lvl = cmd.split(":")[2].upper()
                    from .logging_utils import set_logging_level

                    set_logging_level(self.store, lvl)
                    self._refresh_logging()
                    desc = {
                        "DEBUG": "همه جزئیات حتی ریزترین خطاها",
                        "INFO": "رویدادهای مهم",
                        "WARNING": "فقط هشدارها",
                        "ERROR": "فقط خطاهای بحرانی",
                    }.get(lvl, lvl)
                    await self.send(chat_id, f"✅ سطح لاگ → <b>{escape(lvl)}</b>\n<i>{escape(desc)}</i>")
                    await self.send(
                        chat_id, admin_ui.logs_text(self.store), admin_ui.logs_keyboard(self.store)
                    )
                    self._log_admin_action(chat_id, "logs:level", level=lvl)
                except Exception as e:
                    await self._send_operation_unavailable(chat_id, "admin_log_level", e)
                return
            if cmd == "logs:tail" or cmd.startswith("logs:tail:"):
                try:
                    from .logging_utils import tail_logs

                    lvl = None
                    if cmd.count(":") == 2:
                        lvl = cmd.split(":")[2].upper()
                    lines = tail_logs(
                        n=50, level=lvl if lvl in ("ERROR", "WARNING", "INFO", "DEBUG", "CRITICAL") else None
                    )
                    if not lines:
                        await self.send(
                            chat_id,
                            "📭 هنوز لاگی ثبت نشده — اول «فعال کردن لاگ» را بزن و چند دستور امتحان کن.",
                            admin_ui.logs_keyboard(self.store),
                        )
                    else:
                        text = "\n".join(lines)
                        if len(text) > 3800:
                            import tempfile
                            from pathlib import Path as _P

                            tmp = _P(tempfile.gettempdir()) / f"bidpilot-tail-{chat_id}.log"
                            try:
                                tmp.write_text(text, encoding="utf-8")
                                await self.api.send_document(
                                    chat_id,
                                    tmp,
                                    caption=f"📜 {len(lines)} خط آخر" + (f" — سطح {lvl}" if lvl else ""),
                                )
                                tmp.unlink(missing_ok=True)
                            except Exception:
                                await self.send(
                                    chat_id,
                                    f"<pre>{escape(text[:3800])}</pre>\n<i>... ادامه دارد — {len(lines)} خط</i>",
                                    admin_ui.logs_keyboard(self.store),
                                )
                        else:
                            await self.send(
                                chat_id,
                                f"<b>📜 {len(lines)} خط آخر"
                                + (f" — {escape(lvl)}" if lvl else "")
                                + "</b>\n<pre>"
                                + escape(text)
                                + "</pre>",
                                admin_ui.logs_keyboard(self.store),
                            )
                    self._log_event(
                        "DEBUG",
                        "admin",
                        f"view tail {lvl or 'all'}",
                        chat_id=str(chat_id),
                        lines=str(len(lines)),
                    )
                except Exception as e:
                    await self._send_operation_unavailable(chat_id, "admin_logs_tail", e)
                return
            if cmd == "logs:clear:ask":
                await self.send(
                    chat_id, admin_ui.logs_clear_confirm_text(), admin_ui.logs_clear_confirm_keyboard()
                )
                return
            if cmd == "logs:clear:yes":
                try:
                    from .logging_utils import clear_logs

                    stats = clear_logs(self.store)
                    await self.send(
                        chat_id,
                        f"🧹 لاگ‌ها پاک شد — {stats.get('lines', 0)} خط ({stats.get('size', 0)} بایت) حذف شد.\n<i>لاگ‌نویسی ادامه دارد.</i>",
                        admin_ui.logs_keyboard(self.store),
                    )
                    self._log_admin_action(
                        chat_id,
                        "logs:clear",
                        cleared_lines=str(stats.get("lines")),
                        cleared_size=str(stats.get("size")),
                    )
                except Exception as e:
                    await self._send_operation_unavailable(chat_id, "admin_logs_clear", e)
                return
            if cmd == "logs:download":
                try:
                    from pathlib import Path as _P

                    from .logging_utils import get_log_stats

                    stats = get_log_stats(self.store)
                    target = _P(stats["file"])
                    if not target.exists():
                        await self.send(
                            chat_id,
                            "📭 فایلی برای دانلود نیست — هنوز لاگی ثبت نشده.",
                            admin_ui.logs_keyboard(self.store),
                        )
                        return
                    await self.api.send_document(
                        chat_id,
                        target,
                        caption=f"📜 BidPilot logs — {stats['lines']} خط · {stats['size_mb']} MB · سطح {stats['level']}",
                    )
                    self._log_event(
                        "INFO",
                        "admin",
                        "download logs",
                        chat_id=str(chat_id),
                        file=str(target),
                        size=str(stats["size"]),
                    )
                except Exception as e:
                    await self._send_operation_unavailable(chat_id, "admin_logs_download", e)
                return
            await self.send(chat_id, admin_ui.logs_text(self.store), admin_ui.logs_keyboard(self.store))
            return
        await self.send(chat_id, "دستور ادمین نامعتبر.", admin_ui.admin_main_keyboard())

    async def _handle_admin_set(self, chat_id: str, rest: str) -> None:
        try:
            self._log_event("INFO", "admin", f"admin_set {rest[:150]}", chat_id=str(chat_id), rest=rest[:300])
        except Exception:
            pass
        if not rest or " " not in rest.strip():
            await self.send(
                chat_id,
                "<b>فرمت:</b> <code>/admin_set &lt;key&gt; &lt;value&gt;</code>\nنمونه‌ها:\n"
                "<code>/admin_set pricing.ratio 0.4</code>\n"
                "<code>/admin_set admin.revenue.commission_percent 12</code>\n"
                "<code>/admin_set plan:starter price 350000</code> (میانبر)\n"
                "<code>/admin_set user:8697160216 plan elite</code>\n"
                "<code>/admin_set user:8697160216 extend 30</code>",
            )
            return
        # user:xxx sugar
        rest = rest.strip()
        plan_parts = rest.split()
        if len(plan_parts) >= 2 and plan_parts[0].startswith("plan:") and plan_parts[1] == "limits":
            from .subscriptions.plans import set_plan_limit_override

            if len(plan_parts) != 4:
                await self.send(
                    chat_id,
                    "فرمت سقف پلن: <code>/admin_set plan:free limits max_bids_per_day 20</code>",
                )
                return
            plan_id = plan_parts[0].split(":", 1)[1]
            try:
                value = set_plan_limit_override(self.store, plan_id, plan_parts[2], plan_parts[3])
            except ValueError as exc:
                await self.send(chat_id, f"❌ {escape(str(exc))}")
                return
            key = f"admin.plans.{plan_id}.limits.{plan_parts[2]}"
            self._log_admin_action(chat_id, "plan:limits", key=key, value=str(value))
            await self.send(
                chat_id, f"✅ ذخیره شد و از همین لحظه اعمال می‌شود: <code>{esc(key)} = {value}</code>"
            )
            return
        # handle sugar: plan:xxx, user:xxx
        if rest.startswith("plan:") or rest.startswith("user:"):
            # translate to store keys
            try:
                # plan:starter price 350000 -> admin.plans.starter.price_toman 350000
                if rest.startswith("plan:"):
                    # e.g. plan:starter price 350000
                    left, val = rest.rsplit(" ", 1)
                    _, plan_and_field = left.split(" ", 1)  # "plan:starter" "price"
                    # Actually rest = "plan:starter price 350000" -> left="plan:starter price", val="350000"
                    # Better split 3 parts
                    parts = rest.split()
                    # parts[0]=plan:starter, parts[1]=price, parts[2]=350000 (value may contain spaces? take rest)
                    if len(parts) >= 3:
                        plan_part = parts[0]  # plan:starter
                        field = parts[1]
                        value = " ".join(parts[2:])
                        pid = plan_part.split(":")[1]
                        key_map = {
                            "price": "admin.plans.{}.price_toman",
                            "period": "admin.plans.{}.period_days",
                            "title": "admin.plans.{}.title",
                        }
                        if field in {"price", "period"}:
                            from .subscriptions.plans import PLANS

                            if pid not in PLANS:
                                await self.send(chat_id, f"پلن نامعتبر: {escape(pid)}")
                                return
                        key_tmpl = key_map.get(field, f"admin.plans.{{}}.{field}")
                        key = key_tmpl.format(pid)
                        # try convert numeric
                        try:
                            if field in {"price", "period"} or "price" in key:
                                value = str(int(value.replace(",", "").replace("٬", "")))
                                if int(value) < 0 or (field == "period" and int(value) == 0):
                                    raise ValueError("invalid plan price or period")
                            self.store.set(key, int(value))
                        except ValueError:
                            if field in {"price", "period"}:
                                await self.send(
                                    chat_id, "❌ قیمت باید صفر یا بیشتر و دوره باید بزرگ‌تر از صفر باشد."
                                )
                                return
                            self.store.set(key, value)
                        self._log_admin_action(chat_id, f"plan:{pid}:{field}", key=key, value=value)
                        await self.send(chat_id, f"✅ ذخیره شد: <code>{esc(key)} = {esc(value)}</code>")
                        return
                if rest.startswith("user:"):
                    parts = rest.split()
                    if len(parts) >= 3:
                        user_part = parts[0]  # user:ID
                        field = parts[1]
                        value = " ".join(parts[2:])
                        uid = user_part.split(":")[1]
                        # handle user actions via DB
                        from datetime import timedelta, timezone

                        from sqlalchemy import select

                        from .db import Database
                        from .subscriptions.models import UserAccountRow
                        from .subscriptions.plans import PLANS, get_plan

                        db = Database(
                            str(self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3")
                        )
                        await db.init()
                        async with db.session_factory() as s:
                            row = (
                                await s.execute(
                                    select(UserAccountRow).where(UserAccountRow.telegram_chat_id == str(uid))
                                )
                            ).scalar_one_or_none()
                            if not row:
                                await self.send(chat_id, "کاربر یافت نشد.")
                                await db.dispose()
                                return
                            if field == "plan":
                                plan_id = value.strip().lower()
                                if plan_id not in PLANS:
                                    await self.send(chat_id, f"پلن نامعتبر: {escape(plan_id)}")
                                    await db.dispose()
                                    return
                                plan = get_plan(plan_id)
                                row.plan_id = plan.id
                                row.plan_started_at = datetime.now(timezone.utc)
                                row.plan_expires_at = datetime.now(timezone.utc) + timedelta(
                                    days=plan.period_days
                                )
                                await s.commit()
                                await self.send(
                                    chat_id,
                                    f"✅ پلن {esc(uid)} → <b>{esc(row.plan_id)}</b> تا {esc(row.plan_expires_at.strftime('%Y-%m-%d'))}",
                                )
                            elif field in {"extend", "extend_bonus", "bonus"}:
                                bonus_parts = value.split()
                                days = int(bonus_parts[0])
                                plan_id = bonus_parts[1].lower() if len(bonus_parts) > 1 else row.plan_id
                                if field != "extend" and len(bonus_parts) > 1:
                                    if plan_id not in PLANS:
                                        await self.send(chat_id, f"پلن نامعتبر: {escape(plan_id)}")
                                        await db.dispose()
                                        return
                                    plan_id = get_plan(plan_id).id
                                # extend
                                now = datetime.now(timezone.utc)
                                base = (
                                    row.plan_expires_at
                                    if row.plan_expires_at and row.plan_expires_at > now
                                    else now
                                )
                                row.plan_expires_at = base + timedelta(days=days)
                                if field != "extend" and len(value.split()) > 1:
                                    row.plan_id = plan_id
                                await s.commit()
                                await self.send(
                                    chat_id,
                                    f"✅ تمدید {days} روز برای {esc(uid)} → انقضا {esc(row.plan_expires_at.strftime('%Y-%m-%d'))}",
                                )
                            elif field == "delete" and value.lower() in {"yes", "true", "1"}:
                                await s.delete(row)
                                await s.commit()
                                await self.send(chat_id, f"🗑️ حذف شد: {esc(uid)}")
                            else:
                                await self.send(chat_id, f"فیلد نامعتبر: {esc(field)}")
                        await db.dispose()
                        return
            except Exception as e:
                await self.send(chat_id, f"خطا: {escape(str(e))}")
                return
        # generic store set: key value
        try:
            key, val = rest.split(" ", 1)
            key = key.strip()
            val = val.strip()
            # try json / int / bool
            lowered = val.lower()
            if lowered in {"true", "false", "yes", "no", "on", "off"}:
                b = lowered in {"true", "yes", "on"}
                self.store.set(key, b)
            else:
                try:
                    # int?
                    if val.replace(",", "").replace("٬", "").replace("-", "").isdigit():
                        self.store.set(key, int(val.replace(",", "").replace("٬", "")))
                    elif val.replace(".", "", 1).replace(",", "").isdigit():
                        self.store.set(key, float(val))
                    else:
                        # try json
                        if val.startswith("{") or val.startswith("["):
                            self.store.set(key, json.loads(val))
                        else:
                            self.store.set(key, val)
                except Exception:
                    self.store.set(key, val)
            self._log_admin_action(chat_id, "admin_set", key=key, value=val)
            await self.send(chat_id, f"✅ ذخیره شد: <code>{esc(key)} = {esc(val)}</code>")
        except Exception as e:
            self._log_event(
                "ERROR",
                "admin",
                f"admin_set failed key={key}",
                chat_id=str(chat_id),
                error_type=type(e).__name__,
            )
            await self._send_operation_unavailable(chat_id, "admin_setting_save", e)

    async def _handle_admin_search(self, chat_id: str, rest: str) -> None:
        q = (rest or "").strip()
        if not q:
            await self.send(
                chat_id, "مثال: <code>/admin_search ali</code> یا <code>/admin_search 8697</code>"
            )
            return
        try:
            from sqlalchemy import or_, select

            from .db import Database
            from .subscriptions.models import UserAccountRow

            db = Database(str(self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3"))
            await db.init()
            async with db.session_factory() as s:
                stmt = (
                    select(UserAccountRow)
                    .where(
                        or_(
                            UserAccountRow.telegram_chat_id.contains(q),
                            UserAccountRow.telegram_username.contains(q),
                            UserAccountRow.telegram_first_name.contains(q),
                        )
                    )
                    .limit(10)
                )
                rows = (await s.execute(stmt)).scalars().all()
                if not rows:
                    await self.send(chat_id, "نتیجه‌ای نبود.")
                else:
                    txt = f"<b>نتایج جستجو «{esc(q)}» — {len(rows)} مورد</b>\n{hr()}\n"
                    for r in rows:
                        txt += f"<code>{esc(r.telegram_chat_id)}</code> · @{esc(r.telegram_username or '—')} · {esc(r.plan_id)} · انقضا {esc(r.plan_expires_at.strftime('%Y-%m-%d') if r.plan_expires_at else '—')}\n"
                    await self.send(chat_id, txt)
            await db.dispose()
        except Exception as e:
            await self._send_operation_unavailable(chat_id, "admin_user_search", e)

    async def _handle_broadcast(self, chat_id: str, rest: str) -> None:
        if not rest or len(rest.strip()) < 5:
            await self.send(
                chat_id,
                "متن پیام همگانی را بفرست:\n<code>/broadcast سلام — فردا تخفیف ۲۰٪ برای پلن حرفه‌ای!</code>",
            )
            return
        text = rest.strip()
        # confirmation keyboard
        await self.send(
            chat_id,
            f"<b>پیش‌نمایش پیام همگانی:</b>\n\n{esc(text)}\n\n{hr()}\nآیا ارسال شود به همه کاربران؟",
            {
                "inline_keyboard": [
                    [
                        {"text": "✅ بله، ارسال کن", "callback_data": f"admin:broadcast:confirm:{len(text)}"},
                        {"text": "❌ لغو", "callback_data": "admin:main"},
                    ]
                ]
            },
        )
        # store pending broadcast in memory/flow? simple: store in store temp
        self.store.set("admin.pending_broadcast", text)

    async def _cmd_profile(self, chat_id: str) -> None:
        """Resume this user's queued import without exposing another user's legacy error."""
        from .per_user import get_user
        from .profile_import import pending_import

        user_pending = pending_import(self.store, chat_id=chat_id, include_global=False)
        if user_pending is not None:
            pending = user_pending
            error = str(get_user(self.store, chat_id, "profile.import_error") or "")
        else:
            pending = pending_import(self.store)
            error = str(self.store.get("profile.import_error") or "") if pending else ""

        if pending is not None:
            kind = "فایل PDF" if pending["type"] == "file" else "همان لینک"
            if error:
                message = (
                    f"⚠️ خواندن {kind} کامل نشد؛ اطلاعات قبلی محفوظ است و می‌توانی بدون ارسال دوباره تلاش کنی."
                )
            else:
                message = (
                    f"📥 {kind} هنوز در صف واردسازی است؛ می‌توانی بدون ارسال دوباره، پردازش آن را ادامه بدهی."
                )
            await self.send(
                chat_id,
                message,
                {
                    "inline_keyboard": [
                        [{"text": "🔁 تلاش دوباره", "callback_data": "profile:retry"}],
                        [{"text": "🆕 از نو (انتخاب منبع)", "callback_data": "profile:restart"}],
                    ]
                },
            )
            return
        await self._start_profile_onboarding(chat_id)

    async def _retry_profile_import(self, chat_id: str) -> None:
        from .deps import ensure, has
        from .profile_import import pending_import

        if pending_import(self.store, chat_id=chat_id) is None and pending_import(self.store) is None:
            await self.send(
                chat_id,
                "چیزی در صف نیست (فایل/لینک قبلی پاک شده).\n/profile را بزن و از نو بفرست.",
            )
            return
        if not has("pypdf"):
            import asyncio

            await self.send(chat_id, "📦 اول بسته‌ی pypdf را نصب می‌کنم…")
            ok, _ = await asyncio.to_thread(ensure, "pypdf")
            if not ok:
                await self._send_pdf_install_help(chat_id)
                return
        await self.send(chat_id, "🔁 دوباره تلاش می‌کنم…")
        await self._import_profile_from_pending(chat_id)

    async def _send_pdf_install_help(self, chat_id: str, *, reason: str = "") -> None:
        from .deps import install_command

        head = "❌ نصب خودکار pypdf انجام نشد (اینترنت یا دسترسی نوشتن محیط مجازی)."
        if reason:
            head += f"\n<pre>{escape(reason[:300])}</pre>"
        await self.send(
            chat_id,
            head + "\n\nاین دستور را در همان پوشه‌ی BidPilot اجرا کن:\n"
            f"<code>{escape(install_command('pypdf'))}</code>\n\n"
            "بعد دکمه‌ی «🔁 تلاش دوباره» را بزن — لازم نیست فایل را دوباره بفرستی.",
            {"inline_keyboard": [[{"text": "🔁 تلاش دوباره", "callback_data": "profile:retry"}]]},
        )

    async def _apply_proxy_and_check(self, chat_id: str) -> None:
        """Save the proxy, reconnect Telegram through it, then prove it works."""
        from .network import diagnose, proxy_from_store

        proxy = proxy_from_store(self.store)
        setter = getattr(self.api, "set_proxy", None)
        if setter is not None:
            await setter(proxy)  # next request builds a client with the new proxy
        if proxy:
            await self.send(
                chat_id,
                f"🔌 پروکسی ذخیره شد: <code>{escape(proxy)}</code>\n"
                "دارم تلگرام و هوش مصنوعی را با همین پروکسی تست می‌کنم…",
            )
        else:
            await self.send(chat_id, "✅ پروکسی خاموش شد؛ مستقیم وصل می‌شوم. دارم تست می‌کنم…")

        reach = await diagnose(
            token=str(getattr(self.api, "token", "") or ""),
            llm_check=self._llm_probe(),
            proxy=proxy,
        )
        await self.send(chat_id, reach.summary())
        if reach.telegram:
            await self.send(chat_id, "✅ از این به بعد ربات از همین مسیر وصل می‌شود.")
        else:
            await self.send(
                chat_id,
                "❌ هنوز تلگرام در دسترس نیست. اگر VPN روشن است، پورت پروکسی‌اش را چک کن "
                "(V2Ray/Clash پورت HTTP، مثلاً 10809) و دوباره /proxy بزن.",
                {"inline_keyboard": [[{"text": "🔁 تست دوباره", "callback_data": "llm:test"}]]},
            )

    def _llm_probe(self):
        """A callable ``diagnose`` can await: is the model reachable right now?"""

        async def probe() -> tuple[bool, str]:
            provider = str(self.store.get("llm.provider") or "groq")
            key = self.store.get("llm.api_key") or self.store.get(f"llm.keys.{provider}")
            if not key:
                return False, "کلید تنظیم نشده (/llm)"
            from .llm_providers import get_preset, is_reasoning_model, verify_provider

            preset = get_preset(provider)
            model = str(self.store.get("llm.model") or preset.model)
            ok, message = await verify_provider(
                LLMProvider(
                    id=preset.id,
                    base_url=str(self.store.get("llm.base_url") or preset.base_url),
                    model=model,
                    api_key=str(key),
                    extra_headers=dict(preset.extra_headers),
                ),
                proxy=str(self.store.get("network.proxy") or self.store.get("llm.proxy") or ""),
                reasoning_effort="low" if is_reasoning_model(model) else "",
            )
            return ok, message

        return probe

    async def _cmd_settings(self, chat_id: str) -> None:
        rows = self.store.masked_items()
        if not rows:
            await self.send(chat_id, "هنوز چیزی ذخیره نشده است. /setup")
            return
        body = "\n".join(f"{escape(key)} = {escape(value)}" for key, value in rows[:40])
        await self.send(chat_id, f"<b>تنظیمات ذخیره‌شده</b>\n<pre>{body}</pre>")

    async def _cmd_test(self, chat_id: str) -> None:
        # Per-user test first
        per_provider = get_user_llm_provider_id(self.store, chat_id)
        if per_provider:
            provider = per_provider
            key = get_user_llm_api_key(self.store, chat_id)
        else:
            provider = str(self.store.get("llm.provider") or "groq")
            key = self.store.get("llm.api_key") or self.store.get(f"llm.keys.{provider}")
        if not key:
            await self.send(chat_id, "❌ کلید هوش مصنوعی ثبت نشده. /llm")
            return
        try:
            preset = get_preset(provider)
        except KeyError:
            await self.send(chat_id, f"❌ ارائه‌دهنده‌ی ناشناخته: {escape(provider)}")
            return
        await self.send(chat_id, "⏳ در حال تست کلید هوش مصنوعی…")
        from .llm_providers import is_reasoning_model
        from .network import proxy_from_store

        # Per-user model if exists
        per_model = get_user_llm_model(self.store, chat_id)
        if per_model:
            model = str(per_model)
            base_url = str(get_user(self.store, chat_id, "llm.base_url") or preset.base_url)
        else:
            model = str(self.store.get("llm.model") or preset.model)
            base_url = str(self.store.get("llm.base_url") or preset.base_url)
        proxy = proxy_from_store(self.store)
        ok, message = await verify_provider(
            LLMProvider(
                id=preset.id,
                base_url=base_url,
                model=model,
                api_key=str(key),
                extra_headers=dict(preset.extra_headers),
            ),
            proxy=proxy,
            reasoning_effort="low" if is_reasoning_model(model) else "",
        )
        await self.send(chat_id, ("✅ " if ok else "❌ ") + escape(message))
        if not ok:
            blocked = any(token in message for token in ("403", "۴۰۳", "Forbidden", "پروکسی"))
            hint = "🔌 پروکسی بده" if blocked else "⚙️ انتخاب سرویس/مدل"
            await self.send(
                chat_id,
                "<i>اگر خطا مربوط به کلید نیست (۴۰۳/Forbidden یا خالی بودن پاسخ)، "
                "اول پروکسی یا مدل را عوض کن.</i>",
                {
                    "inline_keyboard": [
                        [{"text": hint, "callback_data": "llm:proxy" if blocked else "cmd:llm"}],
                        [{"text": "🔁 تست دوباره", "callback_data": "llm:test"}],
                    ]
                },
            )
        check = await check_site(self.store, config_path=self.config_path, chat_id=chat_id)
        await self.send(chat_id, check.message(), self._run_keyboard() if check.ok else None)

    # ------------------------------------------------------- new three-door menu
    async def _send_status(self, chat_id: str, text: str) -> int | None:
        """One status message. Returns its id when the transport exposes one."""
        call = getattr(self.api, "call", None)
        if callable(call):
            try:
                result = await call("sendMessage", chat_id=str(chat_id), text=text, parse_mode="HTML")
                if isinstance(result, dict) and result.get("message_id"):
                    return int(result["message_id"])
            except Exception:  # noqa: BLE001 - fall back to the normal sender
                pass
        await self.send(chat_id, text)
        return None

    async def _edit_status(
        self, chat_id: str, message_id: int | None, text: str, markup: dict[str, Any] | None = None
    ) -> None:
        """Edit the one status message; if that fails, send the result once."""
        call = getattr(self.api, "call", None)
        if message_id is not None and callable(call):
            try:
                await call(
                    "editMessageText",
                    chat_id=str(chat_id),
                    message_id=message_id,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=markup or {},
                )
                return
            except Exception:  # noqa: BLE001 - a stale message id is harmless
                pass
        await self.send(chat_id, text, markup)

    async def _show_home(self, chat_id: str) -> None:
        from .bot_menu import home_keyboard, home_text

        await self.send(chat_id, home_text(), home_keyboard())

    def _menu_entries(self) -> list[dict[str, Any]]:
        from .bot_menu import board_label

        labels = {
            "jobvision": "جاب‌ویژن",
            "eestekhdam": "ای استخدام",
            "jobinja": "جابینجا",
        }
        entries = []
        for name in self._job_boards():
            entry = self._job_entry(name)
            enabled = entry is None or bool(entry.enabled)
            entries.append(
                {
                    "name": name,
                    "label": labels.get(name, name),
                    "enabled": enabled,
                    "button": board_label(enabled, labels.get(name, name)),
                }
            )
        return entries

    def _job_boards(self) -> list[str]:
        from .sources.jobs_api import available_job_boards

        return available_job_boards()

    def _job_entry(self, name: str) -> Any:
        try:
            from .config import load_config

            cfg = load_config(self.config_path, store=self.store)
            return cfg.job_source(name)
        except Exception:  # noqa: BLE001 - a broken config shows as enabled with defaults
            return None

    def _marketplace_sites(self, chat_id: str) -> list[tuple[str, str]]:
        from .onboarding import site_label

        _ = chat_id
        return [(name, site_label(name)) for name in ("parscoders", "ponisha", "karlancer")]

    async def _menu_callback(self, chat_id: str, data: str) -> None:
        from .bot_menu import (
            accounts_keyboard,
            accounts_text,
            jobs_keyboard,
            jobs_text,
            projects_keyboard,
            projects_text,
        )

        if data == "menu:home":
            await self._show_home(chat_id)
            return
        if data == "menu:projects":
            await self.send(chat_id, projects_text(), projects_keyboard(self._marketplace_sites(chat_id)))
            return
        if data == "menu:jobs":
            entries = self._menu_entries()
            await self.send(chat_id, jobs_text(entries), jobs_keyboard(entries))
            return
        if data == "menu:accounts":
            rows = self._account_rows(chat_id)
            lines = [accounts_text()] + [str(row["line"]) for row in rows]
            from .profile_store import has_skills, user_profile

            if not has_skills(user_profile(self.store, chat_id)):
                lines.append("مهارتی ثبت نشده؛ از «⚙️ تنظیمات پروفایل» شروع کن.")
            await self.send(chat_id, "\n".join(lines), accounts_keyboard(rows))
            return

    def _account_rows(self, chat_id: str) -> list[dict[str, Any]]:
        from .bot_menu import account_row
        from .credentials import site_credentials
        from .onboarding import site_label

        names = ("parscoders", "ponisha", "karlancer")
        rows = []
        for name in names:
            try:
                connected = site_credentials(name, self.store, chat_id=chat_id).verified_ready
            except Exception:  # noqa: BLE001
                connected = False
            label = site_label(name)
            rows.append(
                {
                    "site": name,
                    "label": label,
                    "connected": connected,
                    "line": account_row(name, label, connected),
                }
            )
        return rows

    async def _jobs_callback(self, chat_id: str, data: str) -> None:
        parts = data.split(":")
        if len(parts) < 3:
            return
        verb, name = parts[1], parts[2]
        entries = {entry["name"]: entry for entry in self._menu_entries()}
        if name not in entries:
            await self.send(chat_id, "این سایت در فهرست نیست. از منو دوباره انتخاب کن.")
            return
        if verb == "off" or not entries[name]["enabled"]:
            from .bot_menu import disabled_board_text

            await self.send(chat_id, disabled_board_text(entries[name]["label"]))
            return
        if verb == "board":
            await self._show_board_jobs(chat_id, name)

    async def _show_board_jobs(self, chat_id: str, name: str) -> None:
        from .bot_menu import (
            error_line,
            job_card_keyboard,
            job_card_text,
            jobs_empty_text,
        )
        from .job_match import match_jobs, skills_for_user
        from .sources.jobs_api import create_job_board

        message_id = await self._send_status(chat_id, "⏳ آگهی‌ها را می‌خوانم…")
        skills = skills_for_user(self.store, chat_id)
        if not skills:
            await self._edit_status(
                chat_id,
                message_id,
                "اول مهارت‌هات رو ثبت کن تا آگهی هم‌خوان پیدا کنم.",
                {"inline_keyboard": [[{"text": "⚙️ تنظیمات پروفایل", "callback_data": "profile:setup"}]]},
            )
            return
        try:
            settings = self._job_board_settings(name)
            board = create_job_board(name, settings)
            try:
                jobs = await board.fetch_jobs(5)
            finally:
                await board.aclose()
            matches = [m for m in match_jobs(jobs, skills) if m.score > 0][:5]
        except Exception as exc:  # noqa: BLE001 - one short line, no traceback
            log.warning("[JOBS][BOT] site=%s failed=%s", name, type(exc).__name__)
            await self._edit_status(chat_id, message_id, error_line("بعداً دوباره تلاش کن."))
            return
        if not matches:
            await self._edit_status(chat_id, message_id, jobs_empty_text())
            return
        await self._edit_status(chat_id, message_id, f"{len(matches)} آگهی هم‌خوان پیدا شد:")
        for index, match in enumerate(matches, 1):
            await self.send(
                chat_id,
                job_card_text(index, match.job, match.score, match.matched),
                job_card_keyboard(match.job.url),
            )

    def _job_board_settings(self, name: str) -> dict[str, Any]:
        from .config import load_config
        from .sources.jobs_api import get_job_board_class, load_yaml, merge_settings

        cfg = load_config(self.config_path, store=self.store)
        entry = cfg.job_source(name)
        cls = get_job_board_class(name)
        merged = merge_settings(load_yaml(cls.config_file), (entry.settings if entry else {}) or {})
        if not merged.get("base_url") and getattr(cls, "default_base_url", ""):
            merged["base_url"] = cls.default_base_url
        return merged

    async def _show_site_projects(self, chat_id: str, site: str) -> None:
        from .bot_menu import error_line
        from .onboarding import site_label

        site = str(site or "").strip().lower()
        message_id = await self._send_status(chat_id, f"⏳ پروژه‌های {escape(site_label(site))} را می‌خوانم…")
        try:
            from .config import get_secrets, load_config
            from .sources import create_source

            cfg = load_config(self.config_path, store=self.store)
            source = create_source(site, {}, cfg, get_secrets())
            try:
                projects = await source.fetch_projects()
            finally:
                await source.aclose()
        except Exception as exc:  # noqa: BLE001
            log.warning("[PROJECTS][BOT] site=%s failed=%s", site, type(exc).__name__)
            await self._edit_status(chat_id, message_id, error_line("بعداً دوباره تلاش کن."))
            return
        if not projects:
            await self._edit_status(chat_id, message_id, "پروژه‌ای پیدا نشد. بعداً دوباره سر بزن.")
            return
        selected = projects[:3]
        self._project_cache[chat_id] = selected
        await self._edit_status(chat_id, message_id, "یک پروژه را انتخاب کن:")
        buttons = [
            [
                {
                    "text": f"{index}. {str(project.title)[:40]}",
                    "callback_data": f"draft:open:{index - 1}",
                }
            ]
            for index, project in enumerate(selected, 1)
        ]
        buttons.append([{"text": "↩️ منو", "callback_data": "menu:home"}])
        await self.send(chat_id, f"{len(selected)} پروژه پیدا شد.", {"inline_keyboard": buttons})

    async def _show_draft(self, chat_id: str, index: int) -> None:
        from .bot_menu import draft_keyboard, draft_text, error_line
        from .onboarding import site_label
        from .profile_store import user_profile
        from .proposals.writer import suggest_price_and_time, write_draft
        from .text_rules import UnsafeTextError

        projects = self._project_cache.get(chat_id) or []
        if index < 0 or index >= len(projects):
            await self.send(chat_id, error_line("دوباره پروژه را انتخاب کن."))
            return
        project = projects[index]
        site = str(getattr(project, "source", "") or self._active_site_name())
        try:
            settings = self._marketplace_settings(site)
            profile = user_profile(self.store, chat_id)
            bid = settings.get("bid") or {}
            variant = int((self._drafts.get(chat_id) or {}).get("variant") or 0)
            suggestion = suggest_price_and_time(project, settings, profile)
            written = write_draft(
                project,
                profile,
                suggestion,
                valid_days=int(bid.get("valid_days") or 7),
                escrow_percent=int(bid.get("escrow_percent") or 0),
                guarantee_percent=int(bid.get("guarantee_percent") or 0),
                site=site,
                variant=variant,
            )
        except UnsafeTextError as exc:
            await self.send(chat_id, f"⛔ {exc}")
            return
        except Exception as exc:  # noqa: BLE001 - one short line, no traceback
            log.warning("[DRAFT][BOT] site=%s failed=%s", site, type(exc).__name__)
            await self.send(chat_id, error_line("دوباره تلاش کن."))
            return
        draft = {
            "site": site,
            "site_label": site_label(site),
            "project_id": str(project.external_id),
            "title": str(project.title),
            "amount": written.amount,
            "days": written.days,
            "valid_days": written.valid_days,
            "escrow_percent": written.escrow_percent,
            "guarantee_percent": written.guarantee_percent,
            "message": written.text,
            "reason": written.reason,
            "mismatch": written.mismatch,
            "variant": variant,
        }
        self._drafts[chat_id] = draft
        await self.send(chat_id, draft_text(draft), draft_keyboard())

    def _active_site_name(self) -> str:
        return str(self.store.get("marketplace.name") or "parscoders")

    def _marketplace_settings(self, site: str) -> dict[str, Any]:
        from .config import get_secrets, load_config
        from .sources import create_source

        cfg = load_config(self.config_path, store=self.store)
        source = create_source(site, {}, cfg, get_secrets())
        return dict(source.site_config())

    async def _draft_callback(self, chat_id: str, data: str) -> None:
        from .bot_menu import confirm_live_blocked_text, edit_prompt_text

        if data.startswith("draft:open:"):
            try:
                index = int(data.split(":")[-1])
            except ValueError:
                return
            await self._show_draft(chat_id, index)
            return
        draft = self._drafts.get(chat_id)
        if not draft:
            await self.send(chat_id, "اول یک پروژه را انتخاب کن.")
            return
        if data == "draft:edit":
            self._draft_edit.add(chat_id)
            await self.send(chat_id, edit_prompt_text())
            return
        if data == "draft:again":
            draft["variant"] = int(draft.get("variant") or 0) + 1
            projects = self._project_cache.get(chat_id) or []
            index = next(
                (i for i, p in enumerate(projects) if str(p.external_id) == draft.get("project_id")),
                0,
            )
            await self._show_draft(chat_id, index)
            return
        if data in {"draft:confirm", "draft:confirm-live"}:
            await self._confirm_draft(chat_id)
            return
        if data == "draft:live-blocked":
            await self.send(chat_id, confirm_live_blocked_text())
            return

    async def _confirm_draft(self, chat_id: str) -> None:
        """Run the checks, stop before any send, report one plain line."""
        from .bot_menu import confirm_text

        draft = self._drafts.get(chat_id) or {}
        if not draft:
            await self.send(chat_id, "اول یک پروژه را انتخاب کن.")
            return
        settings = self._marketplace_settings(str(draft.get("site") or ""))
        live = bool((settings.get("bid") or {}).get("live_submit"))
        if live:
            await self.send(
                chat_id,
                confirm_text(str(draft.get("site_label") or ""), str(draft.get("title") or ""), True),
                {"inline_keyboard": [[{"text": "تأیید دوباره", "callback_data": "draft:live-blocked"}]]},
            )
            return
        await self.send(
            chat_id,
            confirm_text(str(draft.get("site_label") or ""), str(draft.get("title") or ""), False),
            {"inline_keyboard": [[{"text": "↩️ منو", "callback_data": "menu:home"}]]},
        )

    # ---------------------------------------------------------- profile setup
    _SETUP_QUESTIONS: dict[str, str] = {
        "field": "در چه حوزه‌ای کار می‌کنی؟ یکی را انتخاب کن.",
        "skills": "مهارت‌هات را بنویس؛ با کاما یا خط جدید جدا کن.",
        "tools": "ابزارهای اصلی‌ات را بنویس؛ با کاما جدا کن.",
        "years": "چند سال تجربه داری؟ فقط عدد بنویس.",
        "intro": "یک جمله دربارهٔ خودت بنویس.",
        "proof": "یک نمونهٔ واقعی از کارت بنویس (اختیاری).",
    }
    _SETUP_FIELDS = (
        ("app", "📱 اپلیکیشن موبایل"),
        ("web", "🌐 وب و بک‌اند"),
        ("bot", "🤖 ربات"),
        ("ai", "🧠 هوش مصنوعی"),
        ("data", "📊 داده و اسکریپت"),
        ("fix", "🛠 رفع باگ"),
    )

    async def _profile_callback(self, chat_id: str, data: str) -> None:
        if data == "profile:setup":
            await self._profile_question(chat_id, "field")
            return
        if data == "profile:skip":
            await self._profile_advance(chat_id, "")
            return
        if data.startswith("profile:field:"):
            slug = data.split(":", 2)[2]
            label = dict(self._SETUP_FIELDS).get(slug)
            if not label:
                return
            from .profile_store import save_user_profile

            save_user_profile(self.store, chat_id, fields=[label])
            await self._profile_question(chat_id, "skills", note="حوزه ذخیره شد.")
            return
        if data == "profile:edit":
            await self._profile_question(chat_id, "field")

    async def _profile_question(self, chat_id: str, step: str, *, note: str = "") -> None:
        self._profile_setup[chat_id] = step
        text = (note + "\n" if note else "") + self._SETUP_QUESTIONS[step]
        if step == "field":
            rows = [
                [{"text": label, "callback_data": f"profile:field:{slug}"}]
                for slug, label in self._SETUP_FIELDS
            ]
            rows.append([{"text": "⏭ رد کردن", "callback_data": "profile:skip"}])
            await self.send(chat_id, text, {"inline_keyboard": rows})
            return
        await self.send(
            chat_id,
            text,
            {"inline_keyboard": [[{"text": "⏭ رد کردن", "callback_data": "profile:skip"}]]},
        )

    async def _profile_answer(self, chat_id: str, text: str) -> None:
        from .profile_store import save_user_profile

        step = self._profile_setup.get(chat_id, "")
        value = text.strip()
        if value == "/skip" or not value:
            await self._profile_advance(chat_id, "")
            return
        if step in {"skills", "tools"}:
            parts = [part.strip() for part in value.replace("،", ",").replace("\n", ",").split(",")]
            items = [part for part in parts if part]
            if not items:
                await self.send(chat_id, "یک مورد بنویس یا رد کن.")
                return
            if step == "skills":
                save_user_profile(self.store, chat_id, skills=items)
            else:
                save_user_profile(self.store, chat_id, stack=items)
            await self._profile_advance(chat_id, f"{len(items)} مورد ذخیره شد.")
            return
        if step == "years":
            from .text import to_ascii_digits

            digits = "".join(ch for ch in to_ascii_digits(value) if ch.isdigit())
            save_user_profile(self.store, chat_id, years_experience=int(digits or 0))
            await self._profile_advance(chat_id, "سابقه ذخیره شد.")
            return
        if step == "intro":
            save_user_profile(self.store, chat_id, intro=value[:300])
            await self._profile_advance(chat_id, "معرفی ذخیره شد.")
            return
        if step == "proof":
            save_user_profile(self.store, chat_id, proof=value[:300], highlights=[value[:300]])
            await self._profile_advance(chat_id, "نمونه‌کار ذخیره شد.")
            return
        await self._profile_advance(chat_id, "")

    async def _profile_advance(self, chat_id: str, note: str) -> None:
        order = ["field", "skills", "tools", "years", "intro", "proof"]
        current = self._profile_setup.get(chat_id, "field")
        index = order.index(current) if current in order else 0
        if index + 1 < len(order):
            await self._profile_question(chat_id, order[index + 1], note=note)
            return
        self._profile_setup.pop(chat_id, None)
        from .profile_store import user_profile

        profile = user_profile(self.store, chat_id)
        skills = "، ".join(profile.skills) or "ثبت نشده"
        await self.send(
            chat_id,
            f"✅ پروفایل ذخیره شد.\nمهارت‌ها: {skills}\nهر وقت خواستی از «⚙️ تنظیمات پروفایل» عوضش کن.",
            {"inline_keyboard": [[{"text": "👤 حساب‌های من", "callback_data": "menu:accounts"}]]},
        )

    async def _apply_draft_edit(self, chat_id: str, text: str) -> None:
        from .bot_menu import draft_keyboard, draft_text
        from .text_rules import UnsafeTextError, ensure_safe

        self._draft_edit.discard(chat_id)
        draft = self._drafts.get(chat_id)
        if not draft:
            await self.send(chat_id, "اول یک پروژه را انتخاب کن.")
            return
        try:
            draft["message"] = ensure_safe(text.strip()[:1200])
        except UnsafeTextError as exc:
            await self.send(chat_id, f"⛔ {exc}\nمتن تازه را بدون آن مورد بفرست.")
            self._draft_edit.add(chat_id)
            return
        self._drafts[chat_id] = draft
        await self.send(chat_id, draft_text(draft), draft_keyboard())

    async def _cmd_preview(self, chat_id: str) -> None:
        # Block preview until onboarding done
        if is_onboarding_blocked(self.store, chat_id):
            await self.send(
                chat_id,
                "⚠️ اول باید کلید هوش مصنوعی و پروفایل را کامل کنی.\n/ start را بزن تا مرحله ۱ را شروع کنیم.",
            )
            await self._enforce_onboarding(chat_id)
            return
        searching = (
            "🔎 دارم داخل سایت می‌گردم؛ فهرست پروژه‌ها را می‌خوانم و پروژه‌های مرتبط با تخصصت را باز می‌کنم…"
        )
        status = None
        if self.ux.enabled:
            status = self.ux.status(chat_id, "پیش‌نمایش پیشنهاد", ["خواندن فهرست پروژه‌ها", "ساخت متن پیشنهاد"])
            status.note = "ممکن است چند دقیقه طول بکشد"
            await status.start(job_keyboard("preview"))
        else:
            await self.send(chat_id, searching)
        try:
            async with self.ux.action(chat_id, "typing"):
                messages = await self._generate_preview(limit=1, chat_id=chat_id)
        except Exception:
            log.exception("[PREVIEW] generation failed chat_id=%s", chat_id)
            invalidate_preview_proof(self.store, chat_id=chat_id)
            failure = user_error(
                "پیش‌نمایش ساخته نشد", "کلید هوش مصنوعی را با /llm و اتصال را با /test بررسی کن."
            )
            if status is not None:
                await status.finish(failure, markup=job_keyboard("preview", retry=True))
            else:
                await self.send(
                    chat_id,
                    "❌ پیش‌نمایش ساخته نشد؛ جزئیات خطا فقط در لاگ ترمینال ثبت شد. /test و /llm را بررسی کن.",
                )
            return
        if status is not None:
            await status.delete()
        if not messages:
            invalidate_preview_proof(self.store, chat_id=chat_id)
            await self.send(
                chat_id,
                "پروژه‌ای برای پیش‌نمایش پیدا نشد (یا همه با فیلترها/بودجه رد شدند).\n"
                "هنوز آزمایش موفقی ثبت نشده و ارسال واقعی قفل می‌ماند. برای بررسی فیلترها /filters را بزن.",
            )
            return
        proposal_marker = "🧪 <b>پیش‌نمایش پیشنهاد</b>"
        proposal_generated = any(proposal_marker in message for message in messages)
        if proposal_generated:
            mark_preview_ok(
                self.store,
                "preview",
                note=next(m[:200] for m in messages if proposal_marker in m),
                chat_id=chat_id,
            )
        else:
            # A discovery note, adapter warning, or rejection summary is not a
            # generated proposal and must never unlock live submission.
            invalidate_preview_proof(self.store, chat_id=chat_id)
        for message in messages:
            await self.send(chat_id, message)
        notice = next((m for m in messages if llm_help.MARKER in m), "")
        if notice:
            await self.send(
                chat_id,
                "برای رفع مشکل می‌توانی از دکمه‌های زیر استفاده کنی (اختیاری است).",
                llm_help.keyboard("403 Forbidden" if "پروکسی" in notice else ""),
            )
        if not proposal_generated:
            await self.send(
                chat_id,
                "⚠️ این بار متن پیشنهاد واقعی تولید نشد؛ بنابراین آزمایش موفق ثبت نشد و /run در حالت واقعی همچنان قفل است.\n"
                "پس از رفع مشکل و مشاهدهٔ پیش‌نمایش یک پیشنهاد، قفل خودکار باز می‌شود.",
            )
        elif self.store.get("runtime.submit_mode") == "live":
            await self.send(
                chat_id, "✅ یک پیش‌نمایش واقعی از پیشنهاد ساخته شد؛ حالا /run در حالت واقعی باز است."
            )

    async def _generate_preview(self, limit: int = 1, chat_id: str | None = None) -> list[str]:
        """Build a throw-away Application and generate real proposals (per-user LLM)."""
        from .app import build_application
        from .config import Secrets, load_config, reset_secret_cache, secrets_from_store

        reset_secret_cache()
        cfg = load_config(self.config_path)
        # ── Per-user profile: never the shared default ──
        if chat_id is not None:
            from .profile_store import user_profile

            cfg.profile = user_profile(self.store, chat_id)
            cfg.pricing["default_amount"] = int(cfg.profile.default_amount or 0)
        # ── Per-user overrides: LLM key/model isolation ──
        if chat_id is not None:
            try:
                from .per_user import build_user_llm_provider, get_user

                provider = build_user_llm_provider(self.store, chat_id)
                if provider is not None:
                    cfg.llm.provider = provider.id
                    cfg.llm.base_url = provider.base_url
                    cfg.llm.model = provider.model
                    # Also sync pricing per-user
                    strat = get_user(self.store, chat_id, "pricing.strategy")
                    if strat:
                        cfg.pricing["strategy"] = str(strat)
                    hide = get_user(self.store, chat_id, "pricing.hide_price_in_text")
                    if hide is not None:
                        cfg.pricing["hide_price_in_text"] = bool(hide)
                    # bid_percent per-user
                    bp = get_user(self.store, chat_id, "pricing.bid_percent")
                    if bp is not None:
                        try:
                            cfg.pricing["ratio"] = float(int(bp) / 100)
                        except Exception:
                            pass
                    # Profile per-user override for generator
                    stack = get_user(self.store, chat_id, "profile.stack")
                    if stack:
                        cfg.profile.stack = list(stack)
                    fn = get_user(self.store, chat_id, "profile.full_name")
                    if fn:
                        cfg.profile.full_name = str(fn)
                    first = get_user(self.store, chat_id, "profile.first_name")
                    if first:
                        cfg.profile.first_name = str(first)
                    role = get_user(self.store, chat_id, "profile.role")
                    if role:
                        cfg.profile.role = str(role)
                    # Build secrets with per-user key
                    secrets = Secrets()
                    # Inject per-user key into secrets
                    secrets = secrets_from_store(secrets, self.store)
                    # Override with per-user key
                    pid = provider.id
                    # Ensure secrets has the right key for this provider
                    secrets.llm_keys[pid] = provider.api_key or ""
                    secrets.llm_api_key = provider.api_key
                    # Build app with per-user secrets
                    config_name = str(
                        get_user(self.store, chat_id, "marketplace.name")
                        or self.store.get("marketplace.name")
                        or ""
                    )
                    if config_name and not cfg.source(config_name):
                        from .config import SourceConfig

                        cfg.sources = [SourceConfig(type=config_name, settings={})]
                    from .per_user import user_scope

                    # Source adapters resolve and bind this user's site credentials
                    # during construction; without this scope preview silently
                    # falls back to the machine/global account and fails auth gates.
                    with user_scope(chat_id):
                        application = build_application(cfg, secrets)
                    # Continue with per-user application
                    try:
                        await application.db.init()
                        name = config_name if config_name in application.sources else None
                        if name is None:
                            name = next(iter(application.sources), None)
                        if not name:
                            raise RuntimeError("هیچ سایت فریلنسری فعالی تنظیم نشده است. /market")
                        source = application.sources[name]
                        projects = await source.fetch_projects()
                        pricing = _pricing_for(cfg)
                        # Inject per-user LLM into pricing if ai_search
                        if getattr(pricing, "name", "") == "ai_search":
                            try:
                                pricing.llm_provider = provider
                                pricing.llm_config = cfg.llm
                            except Exception:
                                pass
                        generator = application.generator
                        delivery = int(cfg.pricing.get("delivery_days", 14))
                        messages: list[str] = []
                        notes = self._discovery_note(source, len(projects))
                        if notes:
                            messages.append(notes)
                        rejected: dict[str, int] = {}
                        pre_filter_preview = application.filter_preview(defer_budget=True)
                        filter_preview = application.filter_preview()
                        enrich_project = getattr(source, "enrich_project", None)
                        proposals = 0
                        for project in projects:
                            if proposals >= limit:
                                break
                            decision = pre_filter_preview.evaluate(project, listing_stage=True)
                            if not decision:
                                key = decision.reason.split("—")[0].strip()[:90]
                                rejected[key] = rejected.get(key, 0) + 1
                                continue
                            if enrich_project is not None:
                                try:
                                    enriched = await enrich_project(project)
                                    if enriched is not None:
                                        project = enriched
                                except Exception as exc:  # detail is best-effort; strict filters still apply
                                    import logging

                                    logging.getLogger(__name__).warning(
                                        "[PREVIEW][ENRICH-FAILED] source=%s id=%s error_type=%s",
                                        name,
                                        project.external_id,
                                        type(exc).__name__,
                                    )
                            # A preview never submits, so a missing budget must
                            # not dead-end the safety-proof cycle (Ponisha
                            # pages often print no budget at all).
                            decision = filter_preview.evaluate(project, defer_budget=True)
                            if not decision:
                                key = decision.reason.split("—")[0].strip()[:90]
                                rejected[key] = rejected.get(key, 0) + 1
                                continue
                            # Handle ai_search async if needed
                            price = pricing.price(project, project.budget)
                            if hasattr(pricing, "price_async"):
                                try:
                                    # Try async variant for more accurate price (warn slower)
                                    if pricing.name == "ai_search":
                                        await self.send(
                                            chat_id,
                                            "🤖 قیمت هوشمند: دارم قیمت بازار را تحلیل می‌کنم (کمی کندتر)…",
                                        )
                                        price_async = await pricing.price_async(project, project.budget)  # type: ignore
                                        if price_async:
                                            price = price_async
                                except Exception:
                                    pass
                            if price is None:
                                key = "قیمت‌گذاری ممکن نبود (بودجه نامشخص)"
                                rejected[key] = rejected.get(key, 0) + 1
                                continue
                            from .text import parse_days

                            hint = parse_days(project.employer_deadline)
                            bid_delivery = min(delivery, hint) if hint else delivery
                            hide_price = bool(cfg.pricing.get("hide_price_in_text"))
                            proposal = await generator.generate(
                                project, price.amount, bid_delivery, hide_price=hide_price
                            )  # type: ignore[union-attr]
                            deadline_line = (
                                f"⏱ کارفرما: {escape(project.employer_deadline)} | پیشنهاد من: {bid_delivery} روز"
                                if project.employer_deadline
                                else f"⏱ {bid_delivery} روز"
                            )
                            proposals += 1
                            messages.append(
                                "🧪 <b>پیش‌نمایش پیشنهاد</b>\n"
                                f"<b>{escape(project.title)}</b>\n"
                                f"💵 {price.amount:,} تومان | {deadline_line} | 🤖 {escape(proposal.generated_by)}\n"
                                f"🔗 {escape(project.url)}\n"
                                + (
                                    "\n⚠️ بودجهٔ این پروژه در سایت اعلام نشده؛ قیمت پیش‌فرض پروفایل "
                                    "استفاده شد. برای ارسال واقعیِ چنین پروژه‌هایی «بودجه الزامی» را "
                                    "در /filters خاموش کن.\n"
                                    if not (project.budget and project.budget.is_known)
                                    else "\n"
                                )
                                + f"<pre>{escape(proposal.text)}</pre>"
                            )
                        if proposals == 0 and rejected:
                            lines = ["⚠️ <b>هیچ پروژه‌ای از فیلترها نگذشت</b>"]
                            lines += [f"• {count}× {escape(reason)}" for reason, count in rejected.items()]
                            if any("بودجه" in reason and "اعلام نشده" in reason for reason in rejected):
                                lines.append(
                                    "ℹ️ اگر این سایت بودجه را در صفحه نشان نمی‌دهد، در /filters گزینهٔ «بودجه الزامی» را خاموش کن."
                                )
                            lines.append("/filters — قاعده‌ها را ببین یا موقتاً خاموش کن.")
                            messages.append("\n".join(lines))
                        reason = str(getattr(generator, "last_llm_error", "") or "")
                        if messages and reason:
                            messages.insert(
                                0,
                                llm_help.user_message(reason),
                            )
                        return messages
                    finally:
                        await application.close()
            except Exception as e:
                # Fall through to global path on error
                import logging

                logging.getLogger(__name__).debug("per-user preview path failed, fallback to global: %s", e)
        user_scope = None
        if chat_id is not None:
            from .per_user import get_user
            from .per_user import user_scope as _user_scope

            user_scope = _user_scope
            config_name = str(
                get_user(self.store, chat_id, "marketplace.name") or self.store.get("marketplace.name") or ""
            )
        else:
            config_name = str(self.store.get("marketplace.name") or "")
        if config_name and not cfg.source(config_name):
            # the store enabled a source that is not in config.yaml
            from .config import SourceConfig

            cfg.sources = [SourceConfig(type=config_name, settings={})]
        if user_scope is not None:
            with user_scope(chat_id):
                application = build_application(cfg)
        else:
            application = build_application(cfg)
        try:
            await application.db.init()
            name = config_name if config_name in application.sources else None
            if name is None:
                name = next(iter(application.sources), None)
            if not name:
                raise RuntimeError("هیچ سایت فریلنسری فعالی تنظیم نشده است. /market")
            source = application.sources[name]
            projects = await source.fetch_projects()
            pricing = _pricing_for(cfg)
            generator = application.generator
            delivery = int(cfg.pricing.get("delivery_days", 14))
            messages: list[str] = []

            notes = self._discovery_note(source, len(projects))
            if notes:
                messages.append(notes)

            rejected: dict[str, int] = {}
            pre_filter_preview = application.filter_preview(defer_budget=True)
            filter_preview = application.filter_preview()
            enrich_project = getattr(source, "enrich_project", None)
            proposals = 0
            for project in projects:
                if proposals >= limit:
                    break
                decision = pre_filter_preview.evaluate(project, listing_stage=True)
                if not decision:
                    key = decision.reason.split("—")[0].strip()[:90]
                    rejected[key] = rejected.get(key, 0) + 1
                    continue
                if enrich_project is not None:
                    try:
                        enriched = await enrich_project(project)
                        if enriched is not None:
                            project = enriched
                    except Exception as exc:  # detail is best-effort; strict filters still apply
                        import logging

                        logging.getLogger(__name__).warning(
                            "[PREVIEW][ENRICH-FAILED] source=%s id=%s error_type=%s",
                            name,
                            project.external_id,
                            type(exc).__name__,
                        )
                # A preview never submits, so a missing budget must not
                # dead-end the safety-proof cycle (Ponisha pages often print
                # no budget at all).
                decision = filter_preview.evaluate(project, defer_budget=True)
                if not decision:
                    key = decision.reason.split("—")[0].strip()[:90]
                    rejected[key] = rejected.get(key, 0) + 1
                    continue
                price = pricing.price(project, project.budget)
                if price is None:
                    key = "قیمت‌گذاری ممکن نبود (بودجه نامشخص)"
                    rejected[key] = rejected.get(key, 0) + 1
                    continue
                from .text import parse_days

                hint = parse_days(project.employer_deadline)
                bid_delivery = min(delivery, hint) if hint else delivery
                proposal = await generator.generate(project, price.amount, bid_delivery)  # type: ignore[union-attr]
                deadline_line = (
                    f"⏱ کارفرما: {escape(project.employer_deadline)} | پیشنهاد من: {bid_delivery} روز"
                    if project.employer_deadline
                    else f"⏱ {bid_delivery} روز"
                )
                proposals += 1
                messages.append(
                    "🧪 <b>پیش‌نمایش پیشنهاد</b>\n"
                    f"<b>{escape(project.title)}</b>\n"
                    f"💵 {price.amount:,} تومان | {deadline_line} | 🤖 {escape(proposal.generated_by)}\n"
                    f"🔗 {escape(project.url)}\n"
                    + (
                        "\n⚠️ بودجهٔ این پروژه در سایت اعلام نشده؛ قیمت پیش‌فرض پروفایل "
                        "استفاده شد. برای ارسال واقعیِ چنین پروژه‌هایی «بودجه الزامی» را "
                        "در /filters خاموش کن.\n"
                        if not (project.budget and project.budget.is_known)
                        else "\n"
                    )
                    + f"<pre>{escape(proposal.text)}</pre>"
                )
            if proposals == 0 and rejected:
                lines = ["⚠️ <b>هیچ پروژه‌ای از فیلترها نگذشت</b>"]
                lines += [f"• {count}× {escape(reason)}" for reason, count in rejected.items()]
                if any("بودجه" in reason and "اعلام نشده" in reason for reason in rejected):
                    lines.append(
                        "ℹ️ اگر این سایت بودجه را در صفحه نشان نمی‌دهد، در /filters گزینهٔ «بودجه الزامی» را خاموش کن."
                    )
                lines.append("/filters — قاعده‌ها را ببین یا موقتاً خاموش کن.")
                messages.append("\n".join(lines))
            reason = str(getattr(generator, "last_llm_error", "") or "")
            if messages and reason:
                # The template fallback is silent by design; the *reason* must not be.
                messages.insert(
                    0,
                    llm_help.user_message(reason),
                )
            return messages
        finally:
            await application.close()

    @staticmethod
    def _discovery_note(source: Any, project_count: int) -> str:
        """Tell the user what the agent really did — «AI searched» must be verifiable."""
        result = getattr(source, "last_discovery", None)
        error = str(getattr(source, "last_discovery_error", "") or "")
        if result is not None and project_count:
            return f"🧭 {project_count} پروژه از سایت خوانده شد."
        if error:
            # a failed search must not be reported as «nothing found»
            from .sources.discovery import friendly_llm_error

            return (
                "⚠️ جست‌وجوی هوشمند الان انجام نشد؛ با روش ثابت ادامه دادم.\n"
                f"{escape(friendly_llm_error(error))}"
            )
        if result is not None:
            return "🧭 سایت را خواندم ولی پروژهٔ مرتبطی پیدا نشد."
        return ""

    # ----------------------------------------------------------------- flows
    async def _start_flow(
        self,
        chat_id: str,
        name: str,
        questions: Sequence[Question],
        *,
        mark_complete: bool = False,
    ) -> None:
        # Keep *all* questions: later answers can make an earlier question
        # relevant (e.g. choosing "cookie" reveals the cookie field) and
        # _advance skips whatever does not apply at that moment.
        if not any(q.applicable(self.store) for q in questions):
            await self.send(chat_id, "همه‌چیز همین حالا تنظیم است ✅")
            return
        self._flows[chat_id] = Flow(
            name=name, questions=list(questions), index=0, mark_complete=mark_complete
        )
        await self._advance(chat_id)

    async def _advance(self, chat_id: str) -> None:
        flow = self._flows.get(chat_id)
        if flow is None:
            return
        while flow.index < len(flow.questions) and not flow.questions[flow.index].applicable(self.store):
            flow.index += 1
        if flow.index >= len(flow.questions):
            await self._finish_flow(chat_id, flow)
            return
        question = flow.questions[flow.index]
        text = self._question_text(flow, question)
        keyboard = self._choice_keyboard(flow, question)
        await self.send(chat_id, text, keyboard)

    def _visible_count(self, flow: Flow) -> tuple[int, int]:
        """(position, total) of the current question among the ones that apply now."""
        visible = [q for q in flow.questions if q.applicable(self.store)]
        position = visible.index(flow.questions[flow.index]) + 1 if visible else 1
        return position, len(visible)

    def _question_text(self, flow: Flow, question: Question) -> str:
        position, total = self._visible_count(flow)
        step = f"{position}/{total} · {STAGE_TITLES.get(question.stage, '')}"
        lines = [f"<b>{escape(question.text(self.store))}</b>", f"<i>{step}</i>"]
        help_text = question.help_text(self.store)
        if help_text:
            lines.append(escape(help_text))
        choices = question.choice_list(self.store)
        if choices:
            for i, choice in enumerate(choices, 1):
                line = f"{i}) {escape(choice.label)}"
                if choice.description:
                    line += f" — <i>{escape(choice.description)}</i>"
                lines.append(line)
            if question.allow_custom:
                lines.append("یا لحن دلخواهت را با جمله‌ی خودت بنویس.")
        elif question.optional:
            lines.append("<i>برای رد کردن: /skip</i>")
        return "\n".join(lines)

    def _choice_keyboard(self, flow: Flow, question: Question) -> dict[str, Any] | None:
        choices = question.choice_list(self.store)
        rows: list[list[dict[str, str]]] = []
        if choices:
            for i, choice in enumerate(choices):
                rows.append([{"text": choice.label, "callback_data": f"ch:{flow.index}:{i}"}])
        rows.append([{"text": "لغو", "callback_data": "cmd:cancel"}])
        return {"inline_keyboard": rows}

    async def handle_text(self, chat_id: str, text: str, *, message_id: int | str | None = None) -> None:
        flow = self._flows.get(chat_id)
        if flow is None or flow.current is None:
            await self.send(chat_id, "دستور را نمی‌شناسم.\n\n" + HELP_TEXT, self._menu_keyboard())
            return
        await self._consume_answer(chat_id, text, message_id=message_id)

    async def _consume_answer(self, chat_id: str, raw: Any, *, message_id: int | str | None = None) -> None:
        flow = self._flows.get(chat_id)
        if flow is None or flow.current is None:
            return
        question = flow.current
        if question.kind == "secret" and message_id is not None:
            # Delete secret-bearing Telegram messages before validation or persistence.
            # The user can re-send the value if validation fails; the secret must not
            # remain visible in chat history.
            deleter = getattr(self.api, "delete_message", None)
            if callable(deleter):
                try:
                    await deleter(chat_id, message_id)
                except Exception as exc:  # noqa: BLE001 - deletion is best effort
                    log.warning(
                        "Could not delete secret Telegram message chat=%s error=%s",
                        chat_id,
                        type(exc).__name__,
                    )
        try:
            value = parse_answer(question, raw, self.store)
        except QuestionError as exc:
            await self.send(chat_id, f"⚠️ {escape(str(exc))}")
            return

        # ── Per-user LLM key live verification ──
        store_key = question.store_key(self.store)
        if (
            store_key.startswith(f"users.{chat_id}.llm.api_key")
            or store_key == f"users.{chat_id}.llm.api_key"
        ):
            # value is the raw API key
            provider_id = str(self.store.get(f"users.{chat_id}.llm.provider") or "groq").strip().lower()
            # For provider that doesn't require key (ollama), skip verification
            from .llm_providers import get_preset, verify_user_key

            try:
                preset = get_preset(provider_id)
                if preset.requires_key:
                    await self.send(chat_id, "⏳ در حال بررسی کلید… (یک درخواست آزمایشی به سرویس می‌فرستم)")
                    # Determine model to verify against: use currently selected model or preset default
                    model = str(self.store.get(f"users.{chat_id}.llm.model") or preset.model)
                    proxy = str(self.store.get("network.proxy") or self.store.get("llm.proxy") or "")
                    ok, msg = await verify_user_key(provider_id, str(value), model, proxy=proxy)
                    if not ok:
                        # Spec phrase: "API key معتبر نیست" must be reported and block progress
                        await self.send(
                            chat_id,
                            f"❌ <b>API key معتبر نیست</b>\n{escape(msg)}\n\nلطفاً کلید صحیح را دوباره بفرست (یا سرویس را با /llm عوض کن).",
                        )
                        return
                    # Success — now store key and mark verified
                    try:
                        apply_answer(self.store, question, value)
                    except Exception as exc:
                        await self._send_operation_unavailable(chat_id, "llm_key_save", exc)
                        return
                    set_user_llm_verified(self.store, chat_id, True)
                    # Also persist model explicitly if not yet set (apply will handle)
                    await self.send(
                        chat_id,
                        f"✅ {escape(msg)}\nحالا مدل را انتخاب کن — این مدل دقیقاً برای تو ذخیره می‌شود.",
                    )
                    self._log(f"chat {chat_id}: verified LLM key for {provider_id} model {model}")
                    flow.index += 1
                    await self._advance(chat_id)
                    return
            except Exception as e:
                # Fallback: if verification infrastructure fails, still store but warn
                log.warning("Verification failed internally: %s", e)

        # Verify model choice too — test key+model combo (catches deprecated qwen/qwen3-32b etc)
        if store_key.startswith(f"users.{chat_id}.llm.model"):
            provider_id = str(self.store.get(f"users.{chat_id}.llm.provider") or "groq").strip().lower()
            api_key = str(
                self.store.get(f"users.{chat_id}.llm.api_key")
                or self.store.get(f"users.{chat_id}.llm.keys.{provider_id}")
                or ""
            )
            from .llm_providers import get_preset, verify_user_key

            try:
                preset = get_preset(provider_id)
                if preset.requires_key and not api_key:
                    await self.send(
                        chat_id,
                        "⚠️ هنوز کلید API ثبت نشده؛ اول کلید را بفرست یا سرویس بدون کلید (Ollama) انتخاب کن.",
                    )
                    return
                chosen_model = str(value).strip()
                if chosen_model:
                    proxy = str(self.store.get("network.proxy") or self.store.get("llm.proxy") or "")
                    await self.send(
                        chat_id, f"⏳ در حال تست مدل <code>{escape(chosen_model)}</code> با کلید تو…"
                    )
                    ok, msg = await verify_user_key(provider_id, api_key, chosen_model, proxy=proxy)
                    if not ok:
                        if (
                            "مدل یافت نشد" in msg
                            or "model_not_found" in msg.lower()
                            or "does not exist" in msg.lower()
                        ):
                            await self.send(
                                chat_id,
                                f"⚠️ <b>مدل در دسترس نیست</b>\n{escape(msg)}\n\nمدل دیگری از لیست انتخاب کن یا با /llm سرویس را عوض کن.",
                            )
                        else:
                            await self.send(
                                chat_id,
                                f"❌ <b>API key معتبر نیست</b>\n{escape(msg)}\n\nکلید را دوباره چک کن یا مدل دیگری امتحان کن.",
                            )
                        return
                    try:
                        apply_answer(self.store, question, value)
                    except Exception as exc:
                        await self._send_operation_unavailable(chat_id, "llm_model_save", exc)
                        return
                    set_user_llm_verified(self.store, chat_id, True)
                    await self.send(
                        chat_id,
                        f"✅ {escape(msg)}\nاین مدل دقیقاً برای تو ذخیره شد و همه درخواست‌ها با آن انجام می‌شود.",
                    )
                    self._log(f"chat {chat_id}: verified LLM model {chosen_model} for {provider_id}")
                    flow.index += 1
                    await self._advance(chat_id)
                    return
            except Exception as e:
                log.warning("Model verification failed internally: %s", e)
                # fallback to normal storage

        # Per-user profile skip: parse returns KEEP, but we need to store "skip" explicitly to mark onboarding done
        from .onboarding import KEEP as _KEEP

        if value is _KEEP and store_key.startswith(f"users.{chat_id}.profile.source"):
            # raw was skip-like
            normalized = str(raw or "").strip().lower()
            if normalized in {"skip", "/skip", "رد", "بعدا", "-"} or "skip" in normalized or raw == "skip":
                try:
                    from .per_user import set_user

                    set_user(self.store, chat_id, "profile.source", "skip")
                    set_user(self.store, chat_id, "onboarding.profile_skipped", True)
                    self._log(f"chat {chat_id}: profile skip stored")
                    flow.index += 1
                    await self._advance(chat_id)
                    return
                except Exception as e:
                    log.warning("Could not store skip: %s", e)

        try:
            apply_answer(self.store, question, value)
        except Exception as exc:
            await self._send_operation_unavailable(
                chat_id,
                f"setting_save:{question.key}",
                exc,
                message="⚠️ ذخیرهٔ تنظیم انجام نشد. کمی بعد دوباره تلاش کن.",
            )
            return
        if question.store_key(self.store) == "telegram.chat_ids":
            save_chat_id(self.store, chat_id)
        self._log(f"chat {chat_id}: saved {question.store_key(self.store)}")
        # Per-user profile pending import handling
        sk = question.store_key(self.store)
        if sk.endswith("profile.resume_path") or sk.endswith("profile.source_url"):
            await self._import_profile_from_pending(chat_id)
        flow.index += 1
        await self._advance(chat_id)

    async def _finish_flow(self, chat_id: str, flow: Flow) -> None:
        self._flows.pop(chat_id, None)
        # ── New per-user onboarding flows ──
        if flow.name == "user_llm":
            # After LLM provider/key/model done, proceed to profile step
            if not is_llm_onboarding_done(self.store, chat_id):
                await self.send(chat_id, "⚠️ هنوز مرحله‌ی هوش مصنوعی کامل نشده — دوباره /start بزن.")
                return
            await self.send(
                chat_id,
                "✅ <b>کلید تأیید شد و مدل ذخیره شد.</b>\nاین مدل دقیقاً برای تمام درخواست‌های تو استفاده خواهد شد.",
            )
            # Now enforce profile step
            if is_profile_onboarding_done(self.store, chat_id):
                await self.send(chat_id, "✅ پروفایل هم کامل است — می‌ریم به داشبورد.")
                await self._show_dashboard(chat_id)
                # Optionally continue to marketplace/tone/pricing if desired
                return
            await self._start_profile_onboarding(chat_id)
            return
        if flow.name == "user_profile":
            err = str(
                self.store.get(f"users.{chat_id}.profile.import_error")
                or self.store.get("profile.import_error")
                or ""
            )
            if err:
                await self.send(
                    chat_id,
                    "⚠️ خواندن فایل پروفایل کامل نشد؛ اطلاعات قبلی محفوظ است. دوباره /profile را بزن یا دستی وارد کن.",
                )
                return
            if not is_profile_onboarding_done(self.store, chat_id):
                await self.send(chat_id, "✅ پروفایل ذخیره شد.")
                await self._show_dashboard(chat_id)
                return
            if is_marketplace_onboarding_done(self.store, chat_id):
                await self.send(chat_id, "✅ پروفایل ذخیره شد.")
                await self._show_dashboard(chat_id)
                return
            await self.send(
                chat_id, "✅ پروفایل ذخیره شد.\nحالا تنظیمات تکمیلی (سایت، لحن، قیمت‌گذاری) را انجام می‌دهیم."
            )
            try:
                from .onboarding import marketplace_login_site_questions, user_style_questions

                qs = []
                qs.extend(marketplace_login_site_questions(self.store, chat_id))
                qs.extend(user_style_questions(self.store, chat_id))
                qs.extend(user_pricing_questions(self.store, chat_id))
                await self.send(
                    chat_id,
                    "📋 <b>مرحله ۳ — سایت، لحن و قیمت‌گذاری</b>\n"
                    "سایت فریلنسری، لحن پیشنهادات و نحوه قیمت‌گذاری را انتخاب کن.\n"
                    "💡 گزینه هوشمند قیمت‌گذاری (AI جستجوی بازار) کندتر است اما دقیق‌تر — در صورت انتخاب هشدار می‌دهیم.\n"
                    "💡 گزینه «نیازی نیست قیمت را در متن بنویسی» فقط قیمت را در فرم سقف بودجه پر می‌کند.",
                )
                await self._start_flow(chat_id, "user_market_style_pricing", qs, mark_complete=False)
            except Exception as e:
                log.warning("Could not start step 3: %s", e)
                await self._show_dashboard(chat_id)
            return
        if flow.name == "user_market_style_pricing":
            await self.send(chat_id, "✅ تنظیمات تکمیلی ذخیره شد.")
            from .per_user import get_user

            site = (
                str(
                    get_user(self.store, chat_id, "marketplace.login_site")
                    or get_user(self.store, chat_id, "marketplace.name")
                    or ""
                )
                .strip()
                .lower()
            )
            if not site:
                await self.send(chat_id, "⚠️ سایت انتخاب نشده؛ برای اتصال سایت /market را بزن.")
                await self._show_dashboard(chat_id)
                return
            await self._connect_marketplace_site(chat_id, site)
            return
        if flow.mark_complete:
            mark_setup_complete(
                self.store,
                complete=not missing_steps(
                    self.store, chat_id=chat_id, include_recommended=False, include_credentials=False
                ),
            )
            # referral qualification happens async
            try:
                await self._maybe_qualify_referral(chat_id)
            except Exception:
                pass
            await self.send(
                chat_id,
                "✅ تنظیمات ذخیره شد. از این به بعد همه‌چیز از همین تلگرام قابل تغییر است.\n\n"
                + status_text(self.store)
                + "\n\n"
                + self._menu_hint(),
                self._menu_keyboard(),
            )
            selected_site = str(self.store.get("marketplace.name") or "parscoders").strip().lower()
            await self._connect_marketplace_site(chat_id, selected_site)
            return
        if flow.name == "profile":
            error = str(self.store.get("profile.import_error") or "")
            if error:
                await self.send(
                    chat_id,
                    "⚠️ <b>پروفایل با فایل کامل نشد</b> — اطلاعات قبلی دست‌نخورده ماند.\n"
                    "فایل یا لینک را بررسی کن و دوباره تلاش کن.\n\n"
                    "• دوباره فایل/لینک بفرست: /profile\n"
                    "• یا دستی وارد کن: /profile → «ورود دستی»",
                )
                return
            await self.send(chat_id, "✅ پروفایل به‌روز شد.\n\n" + status_text(self.store))
            return
        if flow.name == "style":
            await self.send(
                chat_id,
                "🎭 به‌روز شد.\n"
                + escape(tone_summary(self.store))
                + f"\n💰 قیمت: {bid_percent(self.store)}٪ بودجه‌ی کارفرما"
                + "\n\nبرای دیدن نتیجه: /preview",
            )
            return
        if flow.name == "proxy":
            await self._apply_proxy_and_check(chat_id)
            return
        if flow.name == "mode":
            live = str(self.store.get("runtime.submit_mode")) == "live"
            if live and not preview_is_fresh(self.store, chat_id=chat_id):
                await self.send(
                    chat_id,
                    "🔴 حالت واقعی ثبت شد — ولی تا یک آزمایش موفق، /run واقعی را باز نمی‌کند.\n"
                    "همین حالا /preview را بزن.",
                )
                return
            await self.send(chat_id, "✅ حالت ذخیره شد.")
            return
        if flow.name == "market_login_site":
            from .per_user import get_user

            site = str(get_user(self.store, chat_id, "marketplace.login_site") or "").strip().lower()
            if not site:
                await self.send(chat_id, "⚠️ سایت انتخاب‌شده ثبت نشد؛ دوباره /market را بزن.")
                return
            await self._connect_marketplace_site(chat_id, site)
            return
        if flow.name == "market_login_cookie":
            from .per_user import get_user, set_user

            site = str(get_user(self.store, chat_id, "marketplace.login_site") or "").strip().lower()
            # Replacing a session always invalidates the old live-test mark.
            for cred_field in ("verified", "verified_at", "verified_method"):
                set_user(self.store, chat_id, f"credentials.{site}.{cred_field}", None)
            await self.send(chat_id, f"🔐 نشست «{escape(site_label(site))}» را بررسی می‌کنم…")
            if not await self._post_setup(chat_id, site=site):
                from .onboarding import site_cookie_questions
                from .sitepath.login_manager import get_login_manager

                if get_login_manager().state(site).get("login_state") == "manual_only":
                    await self.send(
                        chat_id,
                        "❌ نشست این سایت تأیید نشد. در مرورگر دوباره وارد حساب شو و کوکیِ تازهٔ همین دامنه را بفرست.",
                    )
                    await self._start_flow(
                        chat_id, "market_login_cookie", site_cookie_questions(self.store, chat_id, site)
                    )
                else:
                    await self._start_smart_login(chat_id, site)
            return
        if flow.name == "market":
            if await self._maybe_smart_login(chat_id):
                return
            await self.send(chat_id, "✅ اطلاعات حساب ثبت شد.")
            await self._maybe_qualify_referral(chat_id)
            await self._post_setup(chat_id)
            return
        await self.send(chat_id, "✅ ذخیره شد.\n\n" + status_text(self.store))

    # ---------------------------------------------------- custom marketplace discovery
    async def _begin_site_add(self, chat_id: str) -> None:
        self._site_add_waiting.add(str(chat_id))
        await self.send(
            chat_id,
            "➕ <b>درخواست سایت جدید</b>\n"
            "نام و لینک سایت را در یک پیام بفرست:\n"
            "<code>پونیشا | https://ponisha.ir</code>\n\n"
            "درخواستت بررسی می‌شود و اگر تأیید شد، مسیر ارسال پیشنهاد همان سایت "
            "را اختصاصی طراحی می‌کنیم و خبرت می‌کنیم.\n"
            "<i>انصراف: /cancel</i>",
        )

    async def _requester_llm_client(self, chat_id: str):
        """The requesting user's OWN verified AI — the check must run on their key, not the system's."""
        from .config import load_config
        from .llm_providers import build_client
        from .per_user import build_user_llm_provider

        provider = build_user_llm_provider(self.store, chat_id)
        if provider is None:
            return None
        return build_client(provider, load_config(store=self.store).llm)

    def _admin_chats(self) -> list[str]:
        try:
            return [str(x) for x in self.store.get_list("telegram.chat_ids") if self._require_admin(str(x))]
        except Exception:
            return []

    async def _process_site_add_input(self, chat_id: str, raw: str) -> None:
        from . import site_requests as sreq
        from .site_registry import get_site_registry

        self._site_add_waiting.discard(str(chat_id))
        try:
            name, url_text = sreq.parse_request(raw)
            base_url = sreq.validate_for_request(url_text)
        except ValueError as exc:
            await self.send(
                chat_id,
                f"⚠️ {escape(str(exc))}\n\nدوباره امتحان کن: /addsite",
                {"inline_keyboard": [[{"text": "➕ تلاش دوباره", "callback_data": "sites:add"}]]},
            )
            return
        name = name or sreq.default_name(base_url)
        client = await self._requester_llm_client(str(chat_id))
        if client is None:
            await self.send(
                chat_id,
                "🔑 <b>برای بررسی درخواست به کلید هوش مصنوعی خودت نیاز داریم.</b>\n"
                "سایت جدید با هوش مصنوعیِ خودِ تو بررسی می‌شود (کسب‌وکار و امنیت سایت)، "
                "و فقط اگر مناسب بود برای مدیر ارسال می‌شود.\n"
                "بعد از ثبت کلید، دوباره /addsite را بزن.",
                {"inline_keyboard": [[{"text": "🔑 ثبت کلید هوش مصنوعی", "callback_data": "cmd:llm"}]]},
            )
            return
        await self.send(chat_id, "⌛ سایت را با هوش مصنوعی خودت بررسی می‌کنم؛ چند لحظه…")
        try:
            report = await sreq.classify_site(base_url, client)
            record = get_site_registry().create_request(
                base_url, name=name, requested_by=str(chat_id), report=report
            )
        except sreq.SiteRejected as exc:
            log.info(
                "Site request rejected chat=%s reason_type=%s",
                chat_id,
                type(exc).__name__,
            )
            await self.send(
                chat_id,
                "❌ <b>این درخواست برای مدیر ارسال نشد.</b>\n"
                "فقط بازارهای پروژهٔ فریلنسری پشتیبانی می‌شوند. نشانی سایت را بررسی کن و دوباره تلاش کن.",
                self._home_keyboard(),
            )
            return
        except ValueError as exc:
            await self.send(chat_id, f"⚠️ {escape(str(exc))}", self._home_keyboard())
            return
        except Exception as exc:
            log.error(
                "[SITE_REQUEST] failed chat=%s error_type=%s",
                chat_id,
                type(exc).__name__,
                exc_info=log.isEnabledFor(logging.DEBUG),
            )
            await self.send(chat_id, "⚠️ ثبت درخواست سایت فعلاً ممکن نیست. کمی بعد دوباره تلاش کن.")
            return
        finally:
            try:
                await client.aclose()
            except Exception:
                pass
        await self.send(
            chat_id,
            f"✅ <b>درخواست «{escape(str(record['name']))}» ثبت شد.</b>\n"
            "مدیر بررسی می‌کند و در هر مرحله همین‌جا خبرت می‌کنم.\n"
            "وضعیت درخواست‌ها: /sites",
            self._home_keyboard(),
        )
        admin_markup = {
            "inline_keyboard": [
                [{"text": "🔎 بررسی درخواست", "callback_data": f"site-review:view:{record['site_id']}"}]
            ]
        }
        for admin_chat in self._admin_chats():
            await self.send(
                admin_chat,
                f"📥 <b>درخواست سایت جدید</b>\n{escape(str(record['name']))} — {escape(str(record['base_url']))}",
                admin_markup,
            )

    def _home_keyboard(self) -> dict:
        return {"inline_keyboard": [[{"text": "🏠 سایت‌ها", "callback_data": "cmd:sites"}]]}

    async def _notify_requester(self, record: dict, stage: str, admin_chat: str, note: str = "") -> None:
        from .site_requests import requester_message

        requester = str(record.get("requested_by") or "")
        text = requester_message(record, stage, note)
        if requester and requester != str(admin_chat) and text:
            await self.send(requester, text, self._home_keyboard())

    async def _site_review_callback(self, chat_id: str, data: str) -> None:
        from . import site_requests as sreq
        from .site_registry import STATUS_PENDING, get_site_registry

        if not self._require_admin(str(chat_id)):
            await self.send(chat_id, "⛔ این بخش فقط برای مدیر است.")
            return
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        site_id = parts[2] if len(parts) > 2 else ""
        action = {"approve": "accept"}.get(action, action)
        registry = get_site_registry()
        try:
            if action == "list":
                records = [r for r in registry.list() if r.get("status") != "rejected"] or []
                records.sort(key=lambda r: (r.get("status") != STATUS_PENDING, str(r.get("created_at"))))
                await self.send(chat_id, sreq.admin_list_text(records), sreq.admin_list_keyboard(records))
                return
            if action in {"guide", "prompt"}:
                record = registry.get(site_id) if site_id else None
                if action == "guide":
                    markup = sreq.admin_detail_keyboard(record) if record else sreq.admin_list_keyboard([])
                    await self.send(chat_id, sreq.ADMIN_GUIDE, markup)
                elif not record:
                    await self.send(chat_id, "درخواست پیدا نشد.")
                else:
                    import tempfile
                    from pathlib import Path

                    with tempfile.TemporaryDirectory() as tmp:
                        path = Path(tmp) / f"prompt-{site_id}.md"
                        path.write_text(sreq.integration_prompt(record), encoding="utf-8")
                        await self.api.send_document(
                            chat_id,
                            path,
                            caption="🧠 این فایل را به AI برنامه‌نویس (Claude Code / Cursor) بده؛ راهنما: «📘 راهنمای ساخت مسیر».",
                        )
                return
            if action == "view":
                record = registry.get(site_id)
                if not record:
                    await self.send(chat_id, "درخواست پیدا نشد.")
                    return
                await self.send(chat_id, sreq.admin_report_text(record), sreq.admin_detail_keyboard(record))
                return
            admin_id = str(chat_id)
            if action == "accept":
                record = registry.accept_for_integration(site_id, admin_id=admin_id)
                stage = "approved_for_integration"
                guide = f"\n\nبرای ساخت مسیر اختصاصی:\n<code>bidpilot site-scaffold {escape(site_id)}</code>"
            elif action == "test":
                record = registry.start_testing(site_id, admin_id=admin_id)
                stage, guide = (
                    "testing",
                    "\n\nسایت فقط برای خودت فعال است؛ پیشنهاد واقعی روی پروژه واقعی بفرست.",
                )
            elif action == "live":
                record = registry.go_live(site_id, admin_id=admin_id)
                stage, guide = "live", ""
            elif action == "suspend":
                record = registry.back_to_testing(site_id, admin_id=admin_id)
                stage, guide = "testing", "\n\nسایت از دسترس کاربران خارج شد."
            elif action == "reject":
                record = registry.reject_request(
                    site_id, admin_id=admin_id, reason="مطابق سیاست‌های ربات نبود"
                )
                stage, guide = "rejected", ""
            else:
                await self.send(chat_id, "درخواست معتبر نیست.")
                return
        except (KeyError, ValueError) as exc:
            await self.send(chat_id, f"⚠️ {escape(str(exc.args[0] if exc.args else exc))}")
            return
        from .sources import available_sources

        available_sources()
        await self.send(
            chat_id,
            f"✅ انجام شد.\n\n{sreq.admin_report_text(record)}{guide}",
            sreq.admin_detail_keyboard(record),
        )
        if stage != "testing" or action == "test":
            await self._notify_requester(
                record, stage, chat_id, "مطابق سیاست‌های ربات نبود" if stage == "rejected" else ""
            )
        try:
            self._log_admin_action(chat_id, f"site_{action}", site_id=site_id)
        except Exception:
            pass

    # ---------------------------------------------------- AI-guided site login
    async def _connect_marketplace_site(self, chat_id: str, site: str) -> bool:
        """Select one marketplace and reuse this user's proven session where possible."""
        from .credentials import site_credentials
        from .user_sites import set_user_sites, user_sites

        site = str(site).strip().lower()
        if site == "mock":
            await self.send(chat_id, "✅ سایت آزمایشی به حساب کاربری نیاز ندارد.")
            return True
        entitlements = await self._entitlements(chat_id)
        selected = [site, *(name for name in user_sites(self.store, chat_id) if name != site)]
        set_user_sites(self.store, chat_id, selected[: max(1, entitlements.max_sites)])
        existing = site_credentials(site, self.store, chat_id=chat_id)
        from .sitepath.login_manager import get_login_manager

        login_manager = get_login_manager()
        # Do not run the adapter/session preflight until the shared login route is
        # ready. Otherwise a perfectly valid saved cookie produces a misleading
        # "login failed" message before the bot even starts learning the route.
        if existing.verified_ready and login_manager.is_available(site):
            if await self._post_setup(chat_id, site=site):
                return True
        login_state = login_manager.state(site).get("login_state")
        if login_state == "manual_only":
            # A previous CAPTCHA/external-auth verdict must not permanently skip
            # discovery. Re-open the site's real login page; the wizard claims the
            # relearning lease and only falls back to a user-owned cookie if the
            # current page still proves that automatic login is unsafe.
            from . import obs

            obs.event(
                "login_manual_only_recheck_requested",
                logging.INFO,
                site=site,
                reason_code="previous_manual_only_verdict",
            )
            await self._start_smart_login(chat_id, site)
            return True
        await self._start_smart_login(chat_id, site)
        return True

    async def _maybe_smart_login(self, chat_id: str) -> bool:
        """Start the site-specific login wizard when the selected site's method is auto."""
        from .per_user import get_user
        from .user_sites import user_sites

        site = (
            str(
                get_user(self.store, chat_id, "marketplace.login_site")
                or get_user(self.store, chat_id, "marketplace.name")
                or self.store.get("marketplace.name")
                or user_sites(self.store, chat_id)[0]
            )
            .strip()
            .lower()
        )
        method = (
            get_user(self.store, chat_id, f"credentials.{site}.method")
            or self.store.get(f"credentials.{site}.method")
            or "auto"
        )
        if str(method).lower() != "auto":
            return False
        await self._start_smart_login(chat_id, site)
        return True

    async def _start_smart_login(self, chat_id: str, site: str) -> None:
        """Offer one button: the user signs in himself, the bot only saves the session."""
        site = str(site or "").strip().lower()
        if site == "mock":
            await self.send(chat_id, "✅ سایت آزمایشی به حساب کاربری نیاز ندارد.")
            return
        set_user(self.store, chat_id, "marketplace.login_site", site)
        label = escape(site_label(site))
        markup = {
            "inline_keyboard": [
                [{"text": f"🔐 ورود به {site_label(site)}", "callback_data": f"login:{site}"}]
            ]
        }
        await self.send(
            chat_id,
            f"🔓 برای «{label}» روی دکمه بزن.\n"
            "صفحه ورود همان سایت در مرورگر این دستگاه باز می‌شود و خودت وارد می‌شوی.\n"
            "رمز، کد پیامکی و شماره را نه می‌بینم و نه ذخیره می‌کنم؛ فقط نشست را نگه می‌دارم.",
            markup,
        )

    async def _run_browser_login(self, chat_id: str, site: str) -> None:
        """Open the site's own login page and wait for this user's signed-in evidence."""
        from .config import get_secrets, load_config
        from .login_service import login_and_save

        label = escape(site_label(site))
        await self.send(
            chat_id,
            f"🔐 صفحه ورود «{label}» باز شد.\n"
            "در همان پنجره با حساب خودت وارد شو و <b>پنجره را خودت نبند</b>.\n"
            "بعد از ورود چند ثانیه صبر کن؛ خودم متوجه می‌شوم، پنجره را می‌بندم و نشست را ذخیره می‌کنم.",
        )
        try:
            cfg = load_config(self.config_path, store=self.store)
            outcome = await login_and_save(
                site,
                chat_id,
                config=cfg,
                secrets=get_secrets(),
                store=self.store,
                headed=True,
            )
        except Exception as exc:  # noqa: BLE001 - never leak a value in the log
            log.warning("[LOGIN] site=%s failed kind=%s", site, type(exc).__name__)
            await self.send(chat_id, "❌ ورود مرورگری شروع نشد. دوباره تلاش کن.")
            return
        # Note: the diagnostic log tail is intentionally NOT sent to the chat —
        # users see only the Persian outcome line; the tail lives in the CLI
        # console and data/logs/login.log for the operator.
        await self.send(chat_id, escape(outcome.message))
        if outcome.ok:
            await self._post_setup(chat_id, site=site)

    async def _login_wizard_message(self, chat_id: str, text: str, message_id: Any) -> bool:
        wizard = self._login_wizards.get(chat_id)
        if wizard is None:
            return False
        if text.startswith("/"):
            if text.split()[0].lower() != "/cancel":
                await self._cancel_login_wizard(chat_id)  # any other command abandons the login
            return False
        result = await wizard.on_text(text, message_id)
        if result is not None:
            await self._login_wizard_done(chat_id, wizard, result)
        return True

    async def _cancel_login_wizard(self, chat_id: str) -> bool:
        wizard = self._login_wizards.pop(chat_id, None)
        if wizard is None:
            return False
        await wizard.cancel()
        client = getattr(wizard, "_llm_client", None)
        if client is not None:
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass
        return True

    async def _login_wizard_done(self, chat_id: str, wizard: Any, result: Any) -> None:
        from .onboarding import site_cookie_questions

        self._login_wizards.pop(chat_id, None)
        client = getattr(wizard, "_llm_client", None)
        if client is not None:
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass
        site = wizard.site
        if result.status != "ok" and result.reason == "manual_cookie":
            set_user(self.store, chat_id, f"credentials.{site}.method", "cookie")
            await self.send(
                chat_id,
                f"🍪 روش اتصال نشست برای «{escape(site_label(site))}» انتخاب شد. "
                "کوکی را فقط پس از ورود مستقیم به همین سایت ارسال کن؛ نشست با آداپتور سایت بررسی می‌شود.\n"
                "مقدار کوکی محرمانه است و فقط در حساب خودت ذخیره می‌شود.",
            )
            await self._start_flow(
                chat_id, "market_login_cookie", site_cookie_questions(self.store, chat_id, site)
            )
            return
        if result.status == "paused":
            # The wizard already sent the short user-facing paused notice.
            return
        if result.status != "ok" and result.reason == "invalid_input":
            await self.send(
                chat_id,
                "❌ سایت چند بار مقدار واردشده را نامعتبر دانست (دکمهٔ ورود فعال نشد) و چیزی ارسال نشد. "
                "قالب شماره/شناسه را بررسی کن (مثلاً شمارهٔ موبایل ۱۱ رقمی با 09 شروع می‌شود) و دوباره /market را اجرا کن.",
            )
            return
        if result.status != "ok" and result.reason == "bad_login":
            if not getattr(wizard.session, "catalog_mode", False):
                try:
                    from .sitepath.login_manager import get_login_manager

                    manager = get_login_manager()
                    state = manager.state(site)
                    if state.get("login_state") == "relearning" and str(
                        state.get("relogin_owner") or ""
                    ) == str(chat_id):
                        manager.mark_paused(
                            site,
                            reason="bad_login_attempts_exhausted",
                            owner_id=chat_id,
                        )
                except Exception as exc:  # noqa: BLE001
                    log.warning(
                        "could not release login-learning lease site=%s error_type=%s",
                        site,
                        type(exc).__name__,
                    )
            await self.send(
                chat_id,
                "❌ سایت اطلاعات ورود را نپذیرفت. مشخصات حساب را بررسی کن و بعداً دوباره /market را اجرا کن.",
            )
            return
        if result.status != "ok" and not getattr(wizard.session, "catalog_mode", False):
            try:
                from .sitepath.login_manager import get_login_manager

                manager = get_login_manager()
                state = manager.state(site)
                method_id = str(getattr(wizard.session, "selected_method_id", "") or "")
                if result.reason in {"captcha", "external_auth", "unsafe_form"}:
                    if method_id and manager.catalog(site) is not None:
                        manager.mark_method_manual_only(
                            site,
                            method_id,
                            reason=f"manual_auth_required:{result.reason}",
                            owner_id=chat_id,
                        )
                    else:
                        manager.mark_manual_only(
                            site, reason=f"manual_login_required:{result.reason}", owner_id=chat_id
                        )
                elif state.get("login_state") == "relearning" and str(
                    state.get("relogin_owner") or ""
                ) == str(chat_id):
                    manager.mark_paused(
                        site, reason=f"catalogue_not_proven:{result.status}", owner_id=chat_id
                    )
                state = manager.state(site)
                if state.get("login_state") not in {"ready", "manual_only"} and result.reason not in {
                    "transient",
                    "llm_error",
                }:
                    from .sitepath.login_wizard import _user_facing_failure

                    await self.send(chat_id, "⏸ " + _user_facing_failure(result.reason or "failed"))
                    return
            except Exception:  # noqa: BLE001
                await self.send(chat_id, "⏸ وضعیت مسیر ورود قابل تأیید نیست؛ سایت برای امنیت متوقف می‌ماند.")
                return
        if result.status == "ok" and result.cookie_header:
            # A freshly issued cookie is unverified until the site's own adapter accepts it.
            for cred_field in ("verified", "verified_at", "verified_method"):
                set_user(self.store, chat_id, f"credentials.{site}.{cred_field}", None)
            set_user(self.store, chat_id, f"credentials.{site}.cookie", result.cookie_header)
            set_user(self.store, chat_id, f"credentials.{site}.method", "cookie")
            # The Bearer token captured from the site's own browser is the real
            # login on sites like Ponisha; it is stored encrypted with the rest.
            set_user(self.store, chat_id, f"credentials.{site}.token", result.api_token or None)
            set_user(
                self.store,
                chat_id,
                f"credentials.{site}.token_expires_at",
                result.api_token_expires_at or None,
            )
            await self._maybe_qualify_referral(chat_id)
            await self._post_setup(chat_id, site=site, login_wizard=wizard)
            return
        # Sign-in is the user's own action in the real browser. No password,
        # code or pasted cookie is ever collected here.
        await self.send(
            chat_id,
            f"⚠️ برای «{escape(site_label(site))}» یک بار ورود در مرورگر لازم است.",
            reply_markup={
                "inline_keyboard": [
                    [
                        {
                            "text": f"🔐 ورود به {site_label(site)}",
                            "callback_data": f"login:{site}",
                        }
                    ]
                ]
            },
        )

    def _release_unverified_login_method(
        self, login_wizard: Any | None, site: str, chat_id: str, *, reason: str
    ) -> None:
        if login_wizard is None or not getattr(login_wizard, "method_lease_claimed", False):
            return
        session = getattr(login_wizard, "session", None)
        method_id = str(getattr(session, "selected_method_id", "") or "")
        if not method_id:
            return
        try:
            from .sitepath.login_manager import get_login_manager

            get_login_manager().release_method_learning(
                site,
                method_id,
                owner_id=chat_id,
                reason=reason,
            )
            login_wizard.method_lease_claimed = False
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "could not release method learning lease site=%s error_type=%s",
                site,
                type(exc).__name__,
            )

    def _confirm_login_method_route(self, login_wizard: Any | None, site: str, chat_id: str) -> None:
        """Keep login selectors ephemeral; only the user's verified session is persisted."""
        session = getattr(login_wizard, "session", None)
        if not getattr(session, "catalog_mode", False):
            return
        # Release any lease left by a legacy caller; adaptive login itself never
        # claims or writes a shared route.
        if getattr(login_wizard, "method_lease_claimed", False):
            self._release_unverified_login_method(
                login_wizard, site, chat_id, reason="adaptive_route_not_persisted"
            )
        try:
            from . import obs

            obs.event(
                "login_runtime_route_not_persisted",
                logging.INFO,
                site=site,
                method_id=str(getattr(session, "selected_method_id", "") or ""),
                reason_code="live_dom_discovery",
                user_session_verified=True,
            )
        except Exception:  # noqa: BLE001 - observability must not affect login completion
            pass

    async def _post_setup(
        self,
        chat_id: str,
        *,
        site: str | None = None,
        login_wizard: Any | None = None,
    ) -> bool:
        """Right after setup: prove the login works, then offer «شروع فعالیت».

        The session was saved by the browser login, so no password, code or
        phone is involved here: only the cookie (or token) is tested.

        Returns True only when this exact user's session is accepted by the
        site's adapter. Login form selectors are discovered live and are not shared.
        """
        from .credentials import site_credentials as _site_credentials
        from .per_user import get_user as _get_user

        site_name = (
            str(
                site
                or _get_user(self.store, chat_id, "marketplace.login_site")
                or _get_user(self.store, chat_id, "marketplace.name")
                or self.store.get("marketplace.name")
                or "parscoders"
            )
            .strip()
            .lower()
        )
        if site_name == "mock":
            return False
        # Never let a global credential for another marketplace make this site look ready.
        creds_ready = _site_credentials(site_name, self.store, chat_id=chat_id).ready
        if not creds_ready:
            self._release_unverified_login_method(
                login_wizard, site_name, chat_id, reason="user_session_not_ready"
            )
            await self.send(
                chat_id,
                f"🔐 هنوز نشست «{escape(site_label(site_name))}» متصل نیست؛ /market را برای همین سایت کامل کن.",
            )
            return False
        self._log(f"checking session for {site_name} chat={chat_id}")
        try:
            check = await check_site(
                self.store,
                config_path=self.config_path,
                chat_id=chat_id,
                site=site_name,
                # the wizard's own browser has just seen this login succeed
                browser_proven=login_wizard is not None,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "site session verification failed site=%s error_type=%s error=%s",
                site_name,
                type(exc).__name__,
                str(exc)[:200],
                exc_info=True,
            )
            self._release_unverified_login_method(
                login_wizard, site_name, chat_id, reason="site_session_verification_error"
            )
            await self.send(
                chat_id,
                "بررسی نهایی نشست این سایت کامل نشد؛ دوباره از /market تلاش کن.",
            )
            return False
        await self.send(chat_id, check.message())
        log.log(
            logging.INFO if check.ok else logging.WARNING,
            "post-login verification site=%s ok=%s session_ok=%s reason_code=%s method=%s",
            site_name,
            check.ok,
            check.session_ok,
            check.reason_code or "ok",
            check.method,
        )
        if not check.ok or (check.method != "none" and not check.session_ok):
            self._release_unverified_login_method(
                login_wizard, site_name, chat_id, reason="site_session_test_failed"
            )
            from .per_user import set_user

            for cred_field in ("verified", "verified_at", "verified_method"):
                set_user(self.store, chat_id, f"credentials.{site_name}.{cred_field}", None)
            return False
        try:
            from .credentials import mark_credentials_verified

            method = "web_session" if check.web_session_state == "logged_in" else check.method
            mark_credentials_verified(self.store, check.site, chat_id=chat_id, method=method)
        except Exception:  # noqa: BLE001
            pass
        self._confirm_login_method_route(login_wizard, site_name, chat_id)
        from .sitepath.login_manager import get_login_manager

        if not get_login_manager().is_available(site_name):
            await self.send(
                chat_id,
                f"✅ نشست حساب «{escape(site_label(site_name))}» تأیید شد، اما موتور ورود برای این سایت در دسترس نیست. "
                "تا ثبت و فعال‌سازی سایت، ارسال پیشنهاد متوقف می‌ماند.",
            )
            return False
        await self.send(
            chat_id,
            "همه‌چیز آماده است. با زدن دکمه‌ی زیر، رصد پروژه‌ها و ارسال پیشنهاد شروع می‌شود.",
            {
                "inline_keyboard": [
                    [{"text": "🚀 شروع فعالیت", "callback_data": "run:ask"}],
                    [
                        {"text": "🧪 پیش‌نمایش", "callback_data": "cmd:preview"},
                        {"text": "📊 وضعیت", "callback_data": "cmd:status"},
                    ],
                ]
            },
        )
        return True

    # ── referral & start with deep link ──────────────────────────
    def _bot_username(self) -> str:
        # Correct bot is @BidPilotIranbot — not @BidPilotBot
        for k in ("telegram.bot_username", "telegram.username", "bot.username", "telegram.bot_id"):
            v = self.store.get(k)
            if v:
                # handle cases where value is "BidPilotIranbot" or "https://t.me/..."
                s = str(v).strip().lstrip("@")
                if "t.me/" in s:
                    s = s.split("t.me/")[-1].split("?")[0].split("/")[0]
                if s:
                    return s
        # Fallback: canonical production bot
        return "BidPilotIranbot"

    async def _ensure_bot_username_cached(self) -> None:
        """If store has no username, try to learn it live from Telegram (getMe)."""
        # Already have it?
        for k in ("telegram.bot_username", "telegram.username", "bot.username"):
            if self.store.get(k):
                return
        try:
            me = await self.api.get_me()  # type: ignore[attr-defined]
            uname = (me or {}).get("username")
            if uname:
                # persist so future referrals use correct link even before next restart
                try:
                    self.store.set("telegram.bot_username", str(uname).lstrip("@"))
                except Exception:
                    pass
        except Exception:
            pass

    async def _handle_referral_start(self, chat_id: str, rest: str) -> bool:
        rest = (rest or "").strip()
        if not rest.lower().startswith("ref_"):
            return False
        code = rest[4:].strip().upper()
        if not code:
            return False
        try:
            from .db import Database
            from .subscriptions.referrals import ReferralManager

            db_url = self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3"
            db = Database(str(db_url))
            await db.init()
            async with db.session_factory() as s:
                rm = ReferralManager(s, bot_username=self._bot_username())
                ok = await rm.record_referral(chat_id, code)
                await s.commit()
                if ok:
                    await self.send(
                        chat_id,
                        f"🎁 خوش آمدید! شما با لینک دوست وارد شدید — کد <code>{code}</code> ثبت شد.\nبا تکمیل اتصال بازار، دوست‌تان پاداش می‌گیرد و شما هم می‌توانید دوستان خود را دعوت کنید: /invite",
                    )
                    # also ensure invitee has code
                    async with db.session_factory() as s2:
                        rm2 = ReferralManager(s2, bot_username=self._bot_username())
                        await rm2.ensure_code(chat_id)
                        await s2.commit()
                    return True
            await db.dispose()
        except Exception as exc:
            import logging

            logging.getLogger(__name__).debug("referral start failed: %s", exc)
        return False

    async def _maybe_qualify_referral(self, chat_id: str) -> None:
        """An invited user counts once they really set the bot up; then the inviter is told.

        "Really" = own AI key verified + profile saved + marketplace account connected
        (anti-abuse: empty throw-away accounts do not earn rewards).
        """
        try:
            from .per_user import (
                is_llm_onboarding_done,
                is_marketplace_onboarding_done,
                is_profile_onboarding_done,
            )

            if not (
                is_llm_onboarding_done(self.store, chat_id)
                and is_profile_onboarding_done(self.store, chat_id)
                and is_marketplace_onboarding_done(self.store, chat_id)
            ):
                return
            from .db import Database
            from .subscriptions.referrals import ReferralManager

            db_url = self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3"
            db = Database(str(db_url))
            await db.init()
            try:
                async with db.session_factory() as s:
                    rm = ReferralManager(s, bot_username=self._bot_username())
                    outcome = await rm.qualify_invitee(chat_id)
                    await s.commit()
            finally:
                await db.dispose()
            if outcome:
                await self._tell_inviter(outcome)
        except Exception as exc:  # noqa: BLE001 - rewards must never break onboarding
            log.debug("referral qualify failed: %s", exc)

    async def _tell_inviter(self, outcome: dict) -> None:
        """Push a clear message to the inviter: friend counted, progress, reward earned."""
        lines = [
            "🎉 <b>یکی از دوستانی که دعوت کردی تنظیمات را کامل کرد!</b>",
            f"👥 دعوت‌های موفق تو: <b>{outcome['total']}</b>",
        ]
        for grant in outcome.get("grants") or []:
            plan = get_plan_title(grant.get("plan"))
            lines.append(
                f"🎁 پاداش فعال شد: <b>{grant.get('days')} روز پلن {plan}</b> — همین الان قابل استفاده است (/account)."
            )
        nxt = outcome.get("next")
        if nxt:
            left = max(0, int(nxt["count"]) - int(outcome["total"]))
            lines.append(f"🎯 تا پاداش بعدی ({nxt['title']}) {left} دعوت دیگر مانده — /invite")
        await self.send(outcome["inviter"], "\n".join(lines))

    async def _cmd_start(self, chat_id: str, rest: str = "") -> None:
        await self._ensure_bot_username_cached()
        if rest:
            await self._handle_referral_start(chat_id, rest)
        await self._ensure_account(chat_id)
        save_chat_id(self.store, chat_id)
        # ── Gate: onboarding must complete before dashboard ──
        if is_onboarding_blocked(self.store, chat_id):
            await self._enforce_onboarding(chat_id)
            return
        # Fallback to legacy global readiness check for old installs (e.g. tests expecting token question)
        try:
            from .onboarding import missing_steps, readiness

            state = readiness(self.store)
            if not state["setup_completed"] or missing_steps(
                self.store, chat_id=chat_id, include_recommended=False
            ):
                # If per-user done but global missing, skip legacy setup and show dashboard
                if is_llm_onboarding_done(self.store, chat_id) and is_profile_onboarding_done(
                    self.store, chat_id
                ):
                    pass
                else:
                    await self.send(
                        chat_id,
                        "✨ <b>به BidPilot خوش آمدی 👋</b>\n"
                        "<i>دستیار هوشمند پیشنهاددهی — بدون .env، همه در تلگرام</i>\n"
                        "─" * 28 + "\n"
                        "بیا در چند سؤال همه‌چیز را تنظیم کنیم — حساب شخصی تو ساخته می‌شود و سقف‌هات فعال می‌شود.\n"
                        "هر وقت خواستی با /cancel متوقف شوی.",
                    )
                    await self._start_flow(chat_id, "setup", all_questions(self.store), mark_complete=True)
                    return
        except Exception:
            pass
        try:
            from .db import Database
            from .subscriptions.manager import SubscriptionManager
            from .subscriptions.referrals import ReferralManager
            from .subscriptions.zarinpal import ZarinpalConfig

            db_url = self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3"
            db = Database(str(db_url))
            await db.init()
            async with db.session_factory() as s:
                mgr = SubscriptionManager(
                    s,
                    zarinpal_config=ZarinpalConfig(
                        merchant_id=str(self.store.get("zarinpal.merchant_id") or "")
                    ),
                )
                await mgr.effective_plan(chat_id)
                rm = ReferralManager(s, bot_username=self._bot_username())
                await rm.ensure_code(chat_id)
                await s.commit()
            await db.dispose()
        except Exception:
            pass
        from .bot_menu import home_keyboard, home_text

        await self.send(chat_id, home_text(), home_keyboard())

    async def _cmd_pick_gateway(self, chat_id: str, plan_id: str) -> None:
        from .bot_ui import gateway_picker_keyboard, gateway_picker_text
        from .subscriptions.plans import get_plan

        plan = get_plan(plan_id)
        if plan.is_free():
            await self.send(chat_id, "پلن رایگان نیازی به پرداخت ندارد — همین حالا فعال است ✅")
            return
        await self.send(chat_id, gateway_picker_text(plan), gateway_picker_keyboard(plan.id))

    async def _cmd_invite(self, chat_id: str) -> None:
        await self._ensure_bot_username_cached()
        try:
            from .db import Database
            from .subscriptions.referrals import MILESTONES, ReferralManager

            db_url = self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3"
            db = Database(str(db_url))
            await db.init()
            bot_user = self._bot_username()
            async with db.session_factory() as s:
                rm = ReferralManager(s, bot_username=bot_user)
                stats = await rm.stats(chat_id)
                await s.commit()
            await db.dispose()
            from .bot_ui import referral_card, referral_keyboard

            txt = referral_card(
                code=stats["code"],
                link=stats["link"],
                bot_username=bot_user,
                total_qualified=stats["total_qualified"],
                pending=stats["pending"],
                next_milestone=stats["next_milestone"],
                recent=stats["recent"],
                milestones=MILESTONES,
            )
            await self.send(chat_id, txt, referral_keyboard(stats["link"], stats["code"]))
        except Exception as exc:
            await self._send_operation_unavailable(chat_id, "referral_display", exc)

    async def _cmd_ref_copy(self, chat_id: str, code: str) -> None:
        try:
            from .db import Database
            from .subscriptions.referrals import ReferralManager

            db_url = self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3"
            db = Database(str(db_url))
            await db.init()
            async with db.session_factory() as s:
                rm = ReferralManager(s, bot_username=self._bot_username())
                _, link = await rm.invite_link(chat_id)
                await s.commit()
            await db.dispose()
            await self.send(
                chat_id,
                f"🔗 لینک دعوت شما:\n<code>{link}</code>\n\nروی لینک بزنید و نگه دارید تا کپی شود، یا از دکمه اشتراک استفاده کنید.",
                {
                    "inline_keyboard": [
                        [{"text": "📤 اشتراک در تلگرام", "url": f"https://t.me/share/url?url={link}"}]
                    ]
                },
            )
        except Exception as exc:
            await self._send_operation_unavailable(chat_id, "referral_copy", exc)

    # ── Subscription & ZarinPal ────────────────────────────────────────
    async def _ensure_account(self, chat_id: str) -> None:
        """Create per-user account row if DB is reachable; never fail the UX."""
        try:
            from .db import Database
            from .subscriptions.manager import SubscriptionManager
            from .subscriptions.zarinpal import ZarinpalConfig

            db_url = self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3"
            # settings_store may hold zarinpal merchant
            merchant = str(
                self.store.get("zarinpal.merchant_id")
                or self.store.get("payments.zarinpal_merchant_id")
                or ""
            )
            sandbox = bool(self.store.get("zarinpal.sandbox"))
            cfg = ZarinpalConfig(merchant_id=merchant, sandbox=sandbox)
            db = Database(str(db_url))
            await db.init()
            async with db.session_factory() as s:
                mgr = SubscriptionManager(s, zarinpal_config=cfg)
                await mgr.get_or_create_user(chat_id)
                await s.commit()
            await db.dispose()
        except Exception:
            log.debug("ensure_account failed (DB not ready yet)", exc_info=True)

    async def _cmd_plans(self, chat_id: str) -> None:
        from .bot_ui import plans_keyboard, plans_overview_text

        await self._ensure_account(chat_id)
        await self.send(chat_id, plans_overview_text(), plans_keyboard())

    async def _cmd_plan_detail(self, chat_id: str, plan_id: str) -> None:
        from .bot_ui import plan_detail_keyboard, plan_detail_text
        from .subscriptions.plans import get_plan

        plan = get_plan(plan_id)
        await self.send(chat_id, plan_detail_text(plan), plan_detail_keyboard(plan))

    async def _cmd_buy(self, chat_id: str, plan_id: str, gateway: str | None = None) -> None:
        from .subscriptions.plans import get_plan

        plan = get_plan(plan_id.strip().lower())
        if plan.is_free():
            await self.send(
                chat_id,
                "پلن رایگان فعال است — نیاز به پرداخت ندارد. ✅\nبرای سقف بالاتر یک پلن پولی بخرید: /plans",
            )
            return
        gw = (gateway or "zibal").lower()
        # friendly label
        try:
            from .subscriptions.gateways import GATEWAYS_META as _GM

            gname = _GM.get(gw, _GM["zarinpal"]).label_fa
        except Exception:
            gname = gw
        await self.send(
            chat_id,
            f"⏳ در حال ساخت لینک پرداخت <b>{escape(gname)}</b> برای <b>{escape(plan.title)}</b> ({escape(plan.formatted_price)}) ...",
        )
        try:
            from .db import Database
            from .subscriptions.manager import SubscriptionManager
            from .subscriptions.zarinpal import ZarinpalConfig

            db_url = self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3"
            merchant = str(
                self.store.get("zarinpal.merchant_id")
                or self.store.get("payments.zarinpal_merchant_id")
                or ""
            )
            sandbox = bool(self.store.get("zarinpal.sandbox"))
            cb = str(self.store.get("zarinpal.callback_url") or "https://bidpilot.local/payment/callback")
            cfg = ZarinpalConfig(merchant_id=merchant, sandbox=sandbox, callback_url=cb)
            db = Database(str(db_url))
            await db.init()
            async with db.session_factory() as s:
                mgr = SubscriptionManager(s, zarinpal_config=cfg)
                payment, url = await mgr.create_payment(chat_id, plan.id, gateway=gw)
                await s.commit()
            await db.dispose()
            from .bot_ui import payment_created_text, payment_keyboard

            await self.send(
                chat_id,
                payment_created_text(plan, url, payment.authority or "", gateway=gw),
                payment_keyboard(payment.authority or "", url, gateway=gw),
            )
        except Exception as exc:
            await self._send_operation_unavailable(
                chat_id,
                "payment_create",
                exc,
                message="⚠️ ساخت پرداخت فعلاً ممکن نشد. وضعیت پرداخت را از /payments بررسی کن و کمی بعد دوباره تلاش کن.",
            )

    async def _cmd_verify(self, chat_id: str, authority: str) -> None:
        await self.send(chat_id, f"⏳ در حال بررسی پرداخت <code>{escape(authority)}</code> در زرین‌پال ...")
        try:
            from .db import Database
            from .subscriptions.manager import SubscriptionManager
            from .subscriptions.zarinpal import ZarinpalConfig

            db_url = self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3"
            merchant = str(
                self.store.get("zarinpal.merchant_id")
                or self.store.get("payments.zarinpal_merchant_id")
                or ""
            )
            sandbox = bool(self.store.get("zarinpal.sandbox"))
            cfg = ZarinpalConfig(merchant_id=merchant, sandbox=sandbox)
            db = Database(str(db_url))
            await db.init()
            async with db.session_factory() as s:
                mgr = SubscriptionManager(s, zarinpal_config=cfg)
                payment, sub = await mgr.verify_payment(authority)
                await s.commit()
                # refresh plan for message
                from .subscriptions.plans import get_plan as _gp

                plan = _gp(payment.plan_id)
                from .bot_ui import payment_verified_text

                await self.send(
                    chat_id,
                    payment_verified_text(plan, payment.ref_id or "—", sub.expires_at if sub else None),
                )
                # referral bonus: if this user was invited, give inviter +7 days
                try:
                    from .subscriptions.referrals import ReferralManager

                    rm2 = ReferralManager(s, bot_username=self._bot_username())
                    inviter = await rm2.inviter_of(chat_id)
                    bonus = await rm2.mark_purchase(chat_id, plan.id)
                    await s.commit()
                    if bonus and inviter:
                        days = bonus[0].get("days", 7)
                        await self.send(
                            inviter,
                            f"🎁 <b>دوستی که دعوت کرده بودی پلن «{escape(plan.title)}» خرید!</b>\n"
                            f"برای تشکر، <b>{days} روز</b> به پلن تو اضافه شد — /account",
                        )
                except Exception:
                    pass
                await self._cmd_account(chat_id)
            await db.dispose()
        except Exception as exc:
            await self._send_operation_unavailable(
                chat_id,
                "payment_verify",
                exc,
                message="⚠️ بررسی پرداخت انجام نشد. وضعیت را از /payments بررسی کن؛ در صورت نیاز دوباره /plans را باز کن.",
            )

    async def _cmd_account(self, chat_id: str) -> None:
        try:
            from .db import Database
            from .subscriptions.manager import SubscriptionManager
            from .subscriptions.zarinpal import ZarinpalConfig

            db_url = self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3"
            merchant = str(self.store.get("zarinpal.merchant_id") or "")
            cfg = ZarinpalConfig(merchant_id=merchant)
            db = Database(str(db_url))
            await db.init()
            async with db.session_factory() as s:
                mgr = SubscriptionManager(s, zarinpal_config=cfg)
                user, plan = await mgr.effective_plan(chat_id)
                # per-user usage from bids table if available
                from .repositories import Repository

                repo = Repository(s)
                ph = await repo.bids_per_hour(user_chat_id=chat_id)
                pd = await repo.bids_per_day(user_chat_id=chat_id)
                pm = await repo.bids_per_month(user_chat_id=chat_id)
                from datetime import datetime, timedelta, timezone

                from .bot_ui import progress_bar, status_card
                from .ratelimit import format_wait
                from .user_sites import plan_sites, user_sites

                now = datetime.now(timezone.utc)
                if user and user.plan_expires_at:
                    expires = (
                        user.plan_expires_at
                        if user.plan_expires_at.tzinfo
                        else user.plan_expires_at.replace(tzinfo=timezone.utc)
                    )
                    days_left = max(0, (expires - now).days)
                    exp = (
                        f"{expires.strftime('%Y/%m/%d')} ({days_left} روز مانده)"
                        if plan.id != "free"
                        else "—"
                    )
                else:
                    exp = "بدون انقضا" if plan.id == "free" else "—"
                usage = {"per_hour": ph, "per_day": pd}
                from .subscriptions.entitlements import entitlements_for_plan

                ent = entitlements_for_plan(plan)
                sp = plan_sites(self.store, chat_id, ent)
                chosen = user_sites(self.store, chat_id)
                waits: list[str] = []
                if ph >= plan.limits.max_bids_per_hour:
                    first = await repo.oldest_bid_since(now - timedelta(hours=1), user_chat_id=str(chat_id))
                    if first:
                        waits.append(
                            f"⏳ ظرفیت ساعتی پر است؛ حدود {format_wait((first + timedelta(hours=1) - now).total_seconds())} دیگر آزاد می‌شود."
                        )
                if pd >= plan.limits.max_bids_per_day:
                    first = await repo.oldest_bid_since(now - timedelta(days=1), user_chat_id=str(chat_id))
                    if first:
                        waits.append(
                            f"⏳ ظرفیت روزانه پر است؛ حدود {format_wait((first + timedelta(days=1) - now).total_seconds())} دیگر آزاد می‌شود."
                        )
                card = (
                    f"<b>👤 حساب {escape(str(chat_id))}</b>\n"
                    f"{plan.badge} <b>{escape(plan.title)}</b> — {escape(plan.tagline)}\n"
                    f"💳 {escape(plan.formatted_price)} · {escape(plan.price_per_day)}\n"
                    f"⏰ انقضا: <b>{exp}</b>\n"
                    f"{'─' * 28}\n"
                    f"<b>مصرف</b>\n"
                    f"ساعتی: {ph}/{plan.limits.max_bids_per_hour} {progress_bar(ph, plan.limits.max_bids_per_hour)}\n"
                    f"روزانه: {pd}/{plan.limits.max_bids_per_day} {progress_bar(pd, plan.limits.max_bids_per_day)}\n"
                    f"ماهانه: {pm}/{plan.limits.max_bids_per_month if plan.limits.max_bids_per_month < 999999 else '∞'}\n"
                    f"فاصله ایمن: {plan.limits.min_seconds_between_bids}s\n"
                    f"{'─' * 28}\n"
                    f"<b>قابلیت‌ها</b>\n"
                    f"🌐 سایت همزمان: {min(len(chosen), plan.limits.max_active_sites)}/{plan.limits.max_active_sites} — "
                    + "، ".join(escape(site_label(n)) for n in chosen[: plan.limits.max_active_sites])
                    + "\n"
                    f"🔎 بررسی تا {plan.limits.max_projects_per_poll} پروژه در هر دور\n"
                    + (
                        f"⏸ منتظر ارتقا: {'، '.join(escape(site_label(n)) for n in sp.paused_by_plan)}\n"
                        if sp.paused_by_plan
                        else ""
                    )
                    + ("".join(w + "\n" for w in waits))
                    + ("\n🎁 ارتقای رایگان با دعوت دوستان: /invite\n" if plan.id == "free" else "")
                )
                await self.send(chat_id, status_card(card, plan, usage), self._menu_keyboard())
            await db.dispose()
        except Exception as exc:
            await self._send_operation_unavailable(
                chat_id,
                "account_display",
                exc,
                message="⚠️ نمایش اطلاعات حساب فعلاً ممکن نیست. کمی بعد دوباره تلاش کن.",
            )

    async def _cmd_zarinpal_guide(self, chat_id: str) -> None:
        from .subscriptions.zarinpal import ZarinpalClient

        guide = ZarinpalClient.setup_guide()
        # also surface current merchant status
        merchant = str(self.store.get("zarinpal.merchant_id") or "")
        sandbox = bool(self.store.get("zarinpal.sandbox"))
        status = f"\n\n<b>وضعیت فعلی:</b>\n• merchant_id: {'<code>' + escape(merchant) + '</code>' if merchant else '<i>تنظیم نشده — پرداخت شبیه‌سازی می‌شود</i>'}\n• حالت: {'سندباکس (تست)' if sandbox else 'واقعی (Production)'}\n\n<i>برای تنظیم: <code>/settings</code> → zarinpal.merchant_id یا دستور: <code>bidpilot settings set zarinpal.merchant_id &lt;MERCHANT&gt;</code></i>"
        await self.send(
            chat_id,
            guide + status,
            {"inline_keyboard": [[{"text": "💳 دیدن پلن‌ها", "callback_data": "cmd:plans"}]]},
        )

    async def _cmd_payments(self, chat_id: str) -> None:
        try:
            from .db import Database
            from .subscriptions.manager import SubscriptionManager
            from .subscriptions.zarinpal import ZarinpalConfig

            db_url = self.store.get("database_url") or "sqlite+aiosqlite:///data/bidpilot.sqlite3"
            db = Database(str(db_url))
            await db.init()
            async with db.session_factory() as s:
                mgr = SubscriptionManager(
                    s,
                    zarinpal_config=ZarinpalConfig(
                        merchant_id=str(self.store.get("zarinpal.merchant_id") or "")
                    ),
                )
                pays = await mgr.list_payments(chat_id, limit=8)
                if not pays:
                    await self.send(chat_id, "🧾 هنوز پرداختی ثبت نشده است.\n/plans برای خرید → زرین‌پال")
                else:
                    lines = ["<b>🧾 آخرین پرداخت‌ها</b>", "─" * 28]
                    for p in pays:
                        lines.append(
                            f"• {p.plan_id} — {p.amount_toman:,} تومان — <b>{escape(p.status)}</b> — <code>{escape(p.authority or '—')}</code>"
                        )
                    await self.send(chat_id, "\n".join(lines))
            await db.dispose()
        except Exception as exc:
            await self._send_operation_unavailable(chat_id, "payments_display", exc)

    # ------------------------------------------------------------------ misc
    @staticmethod
    def _menu_hint() -> str:
        # New professional hint — delegates to bot_ui but kept as text fallback
        from .bot_ui import FOOTER

        return (
            "چه کاری می‌خواهی؟\n"
            "• /run شروع فعالیت (اول یک /preview یا دور آزمایشی لازم است)\n"
            "• /plans پلن‌ها و خرید اشتراک (زرین‌پال) — حرفه‌ای تا ۸۰/ساعت\n"
            "• /account حساب من: سقف ساعتی/روزانه + تاریخ انقضا\n"
            "• /status داشبورد حرفه‌ای با گراف مصرف\n"
            "• /preview دیدن یک پیشنهاد نمونه\n"
            "• /style تغییر لحن، سبک و درصد قیمت\n"
            "• /filters فیلتر پروژه‌ها\n"
            "• /test تست هوش مصنوعی\n"
            f"\n<i>{FOOTER}</i>"
        )

    @staticmethod
    def _menu_keyboard() -> dict[str, Any]:
        # Professional main menu — uses bot_ui for consistency
        try:
            from .bot_ui import main_menu_keyboard

            return main_menu_keyboard()
        except Exception:
            return {
                "inline_keyboard": [
                    [{"text": "🚀 شروع فعالیت", "callback_data": "run:ask"}],
                    [
                        {"text": "🧪 پیش‌نمایش", "callback_data": "cmd:preview"},
                        {"text": "📊 داشبورد", "callback_data": "cmd:status"},
                    ],
                    [
                        {"text": "🌐 سایت‌ها", "callback_data": "cmd:sites"},
                        {"text": "🔑 حساب سایت", "callback_data": "cmd:market"},
                    ],
                    [
                        {"text": "👤 پروفایل", "callback_data": "cmd:profile"},
                        {"text": "💳 پلن‌ها", "callback_data": "cmd:plans"},
                    ],
                    [{"text": "🧹 فیلتر پروژه‌ها", "callback_data": "cmd:filters"}],
                    [{"text": "⚙️ تنظیم مجدد", "callback_data": "cmd:setup"}],
                ]
            }


def _pricing_for(cfg: Any):
    from .pricing.strategy import PricingConfig

    return PricingConfig(**cfg.pricing).build()


def build_bot(
    token: str | None = None,
    *,
    store: SettingsStore | None = None,
    config_path: str = "config/config.yaml",
) -> BotService:
    store = store or get_store()
    token = token or store.get("telegram.bot_token")
    if not token:
        raise RuntimeError(
            "توکن ربات تلگرام تنظیم نشده است.\n"
            "  bidpilot setup            # راه‌اندازی گام‌به‌گام\n"
            "  bidpilot settings set telegram.bot_token <TOKEN>"
        )
    from .network import proxy_from_store

    api = TelegramAPI(str(token), proxy=proxy_from_store(store))
    return BotService(store, api, config_path=config_path)


__all__ = ["BotAPIError", "BotService", "Flow", "TelegramAPI", "build_bot", "HELP_TEXT"]
