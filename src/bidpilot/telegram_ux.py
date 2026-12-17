"""One thin layer for everything the user *sees* while the bot works.

Only the plain Bot API is used (through ``api.call``); nothing here knows about
BidPilot's business logic. Every helper is best-effort: a reaction, a chat action
or a status edit that Telegram refuses is logged and ignored, never raised, so
the real work is never broken by decoration.

Parts
-----
* :meth:`TelegramUX.react`            - ⏳ on receipt, ✅/❌ at the end (old reaction replaced)
* :meth:`TelegramUX.action`           - typing / upload_document / upload_photo, refreshed every ~4 s
* :class:`StatusMessage`              - one message edited in place (steps + progress bar)
* :func:`job_keyboard`                - stop / status / retry buttons for long jobs
* :func:`help_menu` / ``HELP_SECTIONS`` - ``/help`` as inline-button sections
* :func:`spoiler`, :func:`user_error`, :func:`split_html` - message helpers
* :class:`SendQueue`                  - per-chat ordering and spacing so Telegram flood limits are respected
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

log = logging.getLogger(__name__)

MAX_MESSAGE = 4096
SAFE_CHUNK = 3800
#: chat actions are shown for ~5 s by Telegram, so refresh a little sooner
ACTION_REFRESH_SECONDS = 4.0
REACT_WORKING = "⏳"
REACT_DONE = "✅"
REACT_FAILED = "❌"

# --------------------------------------------------------------------- text
_TAG = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9-]*)(?:\s[^>]*)?>")
_SELF_CLOSING_OK = {"b", "i", "u", "s", "a", "code", "pre", "tg-spoiler", "blockquote"}


def spoiler(text: str) -> str:
    """Hide text behind Telegram's spoiler blur (the text is HTML-escaped)."""
    return f"<tg-spoiler>{html.escape(str(text or ''), quote=False)}</tg-spoiler>"


def user_error(what: str, todo: str) -> str:
    """A short error: what happened, then what the user should do."""
    return f"❌ <b>{html.escape(what, quote=False)}</b>\n👉 {html.escape(todo, quote=False)}"


def progress_bar(done: int, total: int, width: int = 10) -> str:
    if total <= 0:
        return "░" * width
    filled = max(0, min(width, round(width * done / total)))
    return "▓" * filled + "░" * (width - filled)


def split_html(text: str, limit: int = SAFE_CHUNK) -> list[str]:
    """Split on line boundaries below ``limit`` characters, keeping HTML tags balanced.

    Telegram rejects a chunk with an unclosed tag, so open tags are closed at the end
    of a chunk and re-opened at the start of the next.
    """
    text = str(text or "")
    if len(text) <= limit:
        return [text] if text else []
    lines = text.split("\n")
    chunks: list[str] = []
    current = ""
    for line in lines:
        # a single huge line: hard-cut it
        while len(line) > limit:
            head, line = line[:limit], line[limit:]
            if current:
                chunks.append(current)
                current = ""
            chunks.append(head)
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return _balance(chunks)


def _balance(chunks: list[str]) -> list[str]:
    out: list[str] = []
    carry: list[tuple[str, str]] = []  # (name, full opening tag)
    for chunk in chunks:
        prefix = "".join(opening for _name, opening in carry)
        stack = list(carry)
        for match in _TAG.finditer(chunk):
            closing, name = match.group(1), match.group(2).lower()
            if name not in _SELF_CLOSING_OK:
                continue
            if closing:
                for index in range(len(stack) - 1, -1, -1):
                    if stack[index][0] == name:
                        del stack[index:]
                        break
            else:
                stack.append((name, match.group(0)))
        suffix = "".join(f"</{name}>" for name, _o in reversed(stack))
        out.append(f"{prefix}{chunk}{suffix}")
        carry = stack
    return out


# ------------------------------------------------------------------ buttons
def _button(text: str, data: str) -> dict[str, str]:
    return {"text": text, "callback_data": data}


def job_keyboard(job: str, *, retry: bool = False) -> dict[str, Any]:
    """Inline buttons under a long job. ``job`` is a short id (≤ 40 chars)."""
    row = [_button("⏹ توقف", f"job:stop:{job}"), _button("📊 وضعیت", f"job:status:{job}")]
    rows = [row]
    if retry:
        rows.append([_button("🔁 تلاش دوباره", f"job:retry:{job}")])
    return {"inline_keyboard": rows}


HELP_SECTIONS: dict[str, tuple[str, str]] = {
    "start": (
        "🚀 شروع سریع",
        "<b>🚀 شروع سریع</b>\n"
        "1️⃣ /start — منوی اصلی و راه‌اندازی\n"
        "2️⃣ /llm — کلید هوش مصنوعی خودت\n"
        "3️⃣ /profile — پروفایل و مهارت‌ها\n"
        "4️⃣ /market — ورود به سایت فریلنسری\n"
        "5️⃣ /preview — دیدن یک پیشنهاد نمونه بدون ارسال\n"
        "6️⃣ /run — شروع رصد خودکار",
    ),
    "sites": (
        "🌐 سایت‌ها",
        "<b>🌐 سایت‌ها</b>\n"
        "• /sites — سایت‌های فعال و سوییچ\n"
        "• /market — حساب و ورود به سایت فعال\n"
        "• /addsite — درخواست سایت جدید (پس از بررسی ادمین فعال می‌شود)\n"
        "• /filters — بودجه، مهارت، کلمه‌ی ممنوع",
    ),
    "proposals": (
        "✍️ پیشنهادها",
        "<b>✍️ پیشنهادها</b>\n"
        "• /style — لحن و درصد قیمت\n"
        "• /preview — پیش‌نمایش بدون ارسال\n"
        "• /mode — آزمایشی یا ارسال واقعی\n"
        "• /run و /stop — شروع و توقف رصد\n"
        "<i>تا وقتی حالت «آزمایشی» است هیچ پیشنهادی واقعاً ثبت نمی‌شود.</i>",
    ),
    "account": (
        "👤 حساب و سقف‌ها",
        "<b>👤 حساب و سقف‌ها</b>\n"
        "• /account — پلن و سقف ساعتی/روزانه\n"
        "• /status — وضعیت زنده\n"
        "• /plans و /invite — ارتقا و دعوت دوستان\n"
        "• /settings — تنظیمات",
    ),
    "problems": (
        "🛠 مشکل دارم",
        "<b>🛠 مشکل دارم</b>\n"
        "• /cancel — لغو کار جاری\n"
        "• /check و /test — بررسی اتصال و کلیدها\n"
        "• /proxy — پروکسی (برای خطای ۴۰۳ یا بسته‌بودن تلگرام)\n"
        "• /deps — وابستگی‌های اختیاری (مرورگر، PDF)",
    ),
}


def help_menu() -> tuple[str, dict[str, Any]]:
    """The ``/help`` landing text and its section buttons (two per row)."""
    text = (
        "<b>BidPilot — راهنما</b>\n"
        "یک بخش را انتخاب کن؛ توضیح همین‌جا باز می‌شود 👇\n"
        "<i>فهرست کامل دستورها: دکمه‌ی «همه‌ی دستورها».</i>"
    )
    buttons = [_button(title, f"help:{key}") for key, (title, _body) in HELP_SECTIONS.items()]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    rows.append([_button("📚 همه‌ی دستورها", "help:all")])
    return text, {"inline_keyboard": rows}


def help_section(key: str, full_text: str = "") -> tuple[str, dict[str, Any]] | None:
    """Text and a «back» keyboard for ``help:<key>`` (``None`` for an unknown key)."""
    back = {"inline_keyboard": [[_button("⬅️ بازگشت به راهنما", "help:menu")]]}
    if key == "menu":
        return help_menu()
    if key == "all":
        return (full_text or "—"), back
    section = HELP_SECTIONS.get(key)
    if section is None:
        return None
    return section[1], back


# --------------------------------------------------------------- send queue
class SendQueue:
    """Serialise sends per chat and keep a minimum gap between them.

    Telegram allows roughly one message per second per chat (and ~30/s overall);
    a burst of reports would otherwise trigger HTTP 429. Different chats run in
    parallel. ``gap=0`` turns spacing off (tests).
    """

    def __init__(self, gap: float = 0.35) -> None:
        self.gap = gap
        self._locks: dict[str, asyncio.Lock] = {}
        self._last: dict[str, float] = {}

    async def run(self, chat_id: str | int, factory: Callable[[], Awaitable[Any]]) -> Any:
        key = str(chat_id)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            wait = self._last.get(key, 0.0) + self.gap - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                return await factory()
            finally:
                self._last[key] = time.monotonic()
                if len(self._last) > 2048:  # forget idle chats
                    cutoff = time.monotonic() - 60
                    self._last = {k: v for k, v in self._last.items() if v > cutoff}
                    self._locks = {k: v for k, v in self._locks.items() if v.locked()}


# --------------------------------------------------------------- the layer
class TelegramUX:
    """Reactions, chat actions and status messages over a ``TelegramAPI``-like object."""

    def __init__(
        self,
        api: Any,
        *,
        refresh: float = ACTION_REFRESH_SECONDS,
        send_gap: float = 0.35,
    ) -> None:
        self.api = api
        self.refresh = refresh
        self.queue = SendQueue(send_gap)
        self._reactions: dict[tuple[str, int], str] = {}

    @property
    def enabled(self) -> bool:
        """False for transports without a raw ``call`` (the test fakes)."""
        return callable(getattr(self.api, "call", None))

    async def _call(self, method: str, **params: Any) -> Any:
        if not self.enabled:
            return None
        try:
            return await self.api.call(method, **params)
        except Exception as exc:  # noqa: BLE001 - decoration must never break the work
            message = str(exc)
            if "not modified" not in message.lower():
                log.debug("Telegram %s skipped: %s", method, message[:160])
            return None

    # ------------------------------------------------------------ reactions
    async def react(self, chat_id: str | int, message_id: int | None, emoji: str | None) -> bool:
        """Replace the bot's reaction on a message (``None`` removes it)."""
        if not message_id:
            return False
        key = (str(chat_id), int(message_id))
        if emoji is None:
            reaction: list[dict[str, str]] = []
        else:
            reaction = [{"type": "emoji", "emoji": emoji}]
        result = await self._call(
            "setMessageReaction", chat_id=str(chat_id), message_id=int(message_id), reaction=reaction
        )
        if result is None:
            return False
        if emoji is None:
            self._reactions.pop(key, None)
        else:
            self._reactions[key] = emoji
            if len(self._reactions) > 4096:
                self._reactions.pop(next(iter(self._reactions)))
        return True

    @contextlib.asynccontextmanager
    async def working(
        self, chat_id: str | int, message_id: int | None, *, action: str = "typing"
    ) -> AsyncIterator[None]:
        """⏳ + chat action while the body runs, then ✅ (or ❌ if it raised)."""
        await self.react(chat_id, message_id, REACT_WORKING)
        try:
            async with self.action(chat_id, action):
                yield
        except BaseException:
            await self.react(chat_id, message_id, REACT_FAILED)
            raise
        else:
            await self.react(chat_id, message_id, REACT_DONE)

    # --------------------------------------------------------- chat actions
    @contextlib.asynccontextmanager
    async def action(self, chat_id: str | int, action: str = "typing") -> AsyncIterator[None]:
        """Show ``typing`` / ``upload_document`` / ``upload_photo``, refreshed until the body ends."""
        task: asyncio.Task | None = None
        if self.enabled:
            await self._call("sendChatAction", chat_id=str(chat_id), action=action)

            async def _keep() -> None:
                while True:
                    await asyncio.sleep(self.refresh)
                    await self._call("sendChatAction", chat_id=str(chat_id), action=action)

            task = asyncio.create_task(_keep())
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    # -------------------------------------------------------------- status
    def status(self, chat_id: str | int, title: str, steps: list[str] | None = None) -> StatusMessage:
        return StatusMessage(self, chat_id, title, steps or [])


class StatusMessage:
    """A single message that is edited as work proceeds, then finished or deleted."""

    MIN_EDIT_GAP = 1.0

    def __init__(self, ux: TelegramUX, chat_id: str | int, title: str, steps: list[str]) -> None:
        self.ux, self.chat_id, self.title = ux, str(chat_id), title
        self.steps = list(steps)
        self.done = 0
        self.note = ""
        self.message_id: int | None = None
        self._last_text = ""
        self._last_edit = 0.0
        self.markup: dict[str, Any] | None = None

    def render(self) -> str:
        lines = [f"⏳ <b>{html.escape(self.title, quote=False)}</b>"]
        total = len(self.steps)
        for index, step in enumerate(self.steps):
            mark = "✅" if index < self.done else ("🔸" if index == self.done else "▫️")
            lines.append(f"{mark} {html.escape(step, quote=False)}")
        if total:
            lines.append(f"{progress_bar(self.done, total)} {self.done}/{total}")
        if self.note:
            lines.append(f"<i>{html.escape(self.note, quote=False)}</i>")
        return "\n".join(lines)

    async def start(self, markup: dict[str, Any] | None = None) -> None:
        self.markup = markup
        params: dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": self.render(),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if markup:
            params["reply_markup"] = markup
        result = await self.ux.queue.run(self.chat_id, lambda: self.ux._call("sendMessage", **params))
        if isinstance(result, dict):
            self.message_id = result.get("message_id")
        self._last_text, self._last_edit = params["text"], time.monotonic()

    async def update(self, done: int | None = None, note: str | None = None, *, force: bool = False) -> None:
        if done is not None:
            self.done = max(0, min(done, len(self.steps)))
        if note is not None:
            self.note = note
        await self._edit(self.render(), self.markup, force=force)

    async def finish(self, text: str, *, markup: dict[str, Any] | None = None) -> None:
        """Replace the status with the final text (buttons removed unless ``markup``)."""
        await self._edit(text, markup, force=True)

    async def delete(self) -> None:
        if self.message_id:
            await self.ux._call("deleteMessage", chat_id=self.chat_id, message_id=self.message_id)
            self.message_id = None

    async def _edit(self, text: str, markup: dict[str, Any] | None, *, force: bool) -> None:
        if not self.message_id or text == self._last_text:
            return
        if not force and time.monotonic() - self._last_edit < self.MIN_EDIT_GAP:
            return  # too soon; the next update carries the newest state
        params: dict[str, Any] = {
            "chat_id": self.chat_id,
            "message_id": self.message_id,
            "text": text[:MAX_MESSAGE],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": markup or {"inline_keyboard": []},
        }
        await self.ux._call("editMessageText", **params)
        self._last_text, self._last_edit = text, time.monotonic()
