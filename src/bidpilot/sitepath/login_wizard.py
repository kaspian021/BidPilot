"""Telegram conversation that logs a user into a marketplace with the learned login path.

Pure logic with injected callbacks (send / delete / done) so the bot stays thin and the
whole conversation can be tested without Telegram or a browser. Secrets typed by the user
(password, SMS code) are deleted from the chat right after being read and never stored.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from html import escape
from typing import Any

from .login_manager import LoginPathManager
from .login_runner import LoginOutcome, LoginSession
from .login_schema import LoginInput

log = logging.getLogger(__name__)

MAX_BAD_ATTEMPTS = 3
Send = Callable[[str], Awaitable[Any]]


@dataclass
class WizardResult:
    #: ok | fallback | cancelled
    status: str
    cookie_header: str = ""
    reason: str = ""


@dataclass
class LoginWizard:
    site: str
    label: str
    base_url: str
    login_url: str
    manager: LoginPathManager
    send: Send
    delete_message: Callable[[Any], Awaitable[Any]]
    llm: Any | None = None
    user_agent: str = ""
    session: LoginSession | None = None
    version: int | None = None
    inputs: list[LoginInput] = field(default_factory=list)
    values: list[str] = field(default_factory=list)
    bad_attempts: int = 0
    finished: bool = False

    # ------------------------------------------------------------------ start
    async def start(self) -> WizardResult | None:
        known = self.manager.stored(self.site) is not None
        await self.send(
            f"🔎 {'در حال آماده‌سازی ورود' if known else 'در حال بررسی صفحهٔ ورود'} «{escape(self.label)}» …\n"
            f"<i>{'چند ثانیه' if known else 'برای اولین بار چند دقیقه طول می‌کشد؛ بعد از این برای همه سریع است'}.</i>"
        )
        self.session, self.version = self.manager.new_session(
            site=self.site,
            base_url=self.base_url,
            login_url=self.login_url,
            llm=self.llm,
            user_agent=self.user_agent,
        )
        outcome = await self.session.open()
        return await self._handle(outcome)

    # --------------------------------------------------------------- messages
    async def on_text(self, text: str, message_id: Any = None) -> WizardResult | None:
        """Called with each message of the user while the wizard is active."""
        if self.finished or self.session is None or not self.inputs:
            return None
        current = self.inputs[len(self.values)]
        if current.secret and message_id is not None:
            try:
                await self.delete_message(message_id)  # remove password / code from the chat
            except Exception:  # noqa: BLE001
                pass
        value = text.strip()
        if not value:
            await self.send("مقدار خالی است؛ دوباره بفرست یا /cancel.")
            return None
        self.values.append(value)
        if len(self.values) < len(self.inputs):
            await self._ask_next()
            return None
        values, self.values = self.values, []
        await self.send("⏳ در حال ورود …")
        outcome = await self.session.submit(values)
        return await self._handle(outcome)

    async def cancel(self) -> None:
        self.finished = True
        if self.session is not None:
            await self.session.close()

    # --------------------------------------------------------------- internals
    async def _ask_next(self) -> None:
        item = self.inputs[len(self.values)]
        lines = [f"✍️ <b>{escape(item.label)}</b> را بفرست"]
        if item.hint:
            lines.append(f"<i>مثلاً {escape(item.hint)}</i>")
        if item.secret:
            lines.append("🔒 همین‌که پیامت را خواندم از چت پاکش می‌کنم و جایی ذخیره نمی‌شود.")
        lines.append("برای انصراف: /cancel")
        await self.send("\n".join(lines))

    async def _finish(self, result: WizardResult) -> WizardResult:
        self.finished = True
        if self.session is not None:
            await self.session.close()
        return result

    async def _handle(self, outcome: LoginOutcome) -> WizardResult | None:
        assert self.session is not None
        self.manager.record(self.site, self.version, self.session, outcome)
        if outcome.status == "need_input":
            self.inputs, self.values = outcome.inputs, []
            if outcome.user_note:
                await self.send(f"ℹ️ {escape(outcome.user_note)}")
            await self._ask_next()
            return None
        if outcome.status == "ok":
            await self.send(
                f"✅ وارد حساب «{escape(self.label)}» شدی.\n"
                "<i>فقط نشست ورود ذخیره شد؛ رمز و کد پیامکی جایی ذخیره نمی‌شود.</i>"
            )
            return await self._finish(WizardResult("ok", cookie_header=outcome.cookie_header))
        if outcome.status == "bad_login":
            self.bad_attempts += 1
            if self.bad_attempts >= MAX_BAD_ATTEMPTS:
                await self.send(
                    "❌ چند بار پشت‌سرهم ورود قبول نشد؛ مطمئن شو اطلاعات حساب درست است و بعداً دوباره امتحان کن."
                )
                return await self._finish(WizardResult("fallback", reason="bad_login"))
            note = f"«{escape(outcome.message)}»" if outcome.message else ""
            await self.send(f"❌ سایت ورود را قبول نکرد {note}\nیک بار دیگر امتحان کنیم.")
            self.inputs, self.values = outcome.inputs or self.inputs, []
            await self._ask_next()
            return None
        reasons = {
            "captcha": "این سایت کپچا دارد و ربات نمی‌تواند (و نباید) آن را دور بزند.",
            "structural": "ظاهر صفحهٔ ورود نسبت به دفعهٔ قبل عوض شده؛ مسیر ورود دوباره یاد گرفته می‌شود، چند دقیقهٔ دیگر دوباره امتحان کن.",
            "transient": f"الان به صفحهٔ ورود دسترسی نداشتم ({escape(outcome.message)}).",
        }
        await self.send(
            "⚠️ "
            + reasons.get(outcome.status, f"ورود خودکار نشد: {escape(outcome.message)}")
            + "\nبا روش «کوکی نشست» حسابت را وصل می‌کنیم؛ همان‌جا راهنما هست."
        )
        return await self._finish(WizardResult("fallback", reason=outcome.status))
