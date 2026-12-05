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
from .login_schema import LoginInput, LoginMethodOption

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
    send_hourglass: Callable[[], Awaitable[Any]] | None = None
    llm: Any | None = None
    user_agent: str = ""
    requester_id: str = ""
    session: LoginSession | None = None
    version: int | None = None
    inputs: list[LoginInput] = field(default_factory=list)
    method_options: list[LoginMethodOption] = field(default_factory=list)
    values: list[str] = field(default_factory=list)
    bad_attempts: int = 0
    finished: bool = False

    # ------------------------------------------------------------------ start
    async def start(self) -> WizardResult | None:
        state = self.manager.state(self.site) if hasattr(self.manager, "state") else {}
        owner = str(state.get("relogin_owner") or "")
        if state.get("login_state") == "relearning" and owner and owner != self.requester_id:
            if self.send_hourglass is not None:
                await self.send_hourglass()
            await self.send(
                f"مسیر ورود «{escape(self.label)}» در حال به‌روزرسانی توسط کاربر دیگری است؛ "
                "تا پایان آزمون از این سایت استفاده نمی‌کنیم."
            )
            return await self._finish(WizardResult("paused", reason="relearning_by_other"))
        current_state = state.get("login_state")
        pending = self.manager.pending(self.site) if hasattr(self.manager, "pending") else None
        # Reuse a provisional path after bad credentials/cancellation; only re-run
        # the AI analysis when no validated draft exists.
        force_learn = current_state in {"paused", "relearning", "unlearned"} and pending is None
        if current_state in {"paused", "unlearned"} and hasattr(self.manager, "mark_relearning"):
            reason = "initial_login_learning" if current_state == "unlearned" else "retry_after_pause"
            claimed = self.manager.mark_relearning(self.site, owner_id=self.requester_id, reason=reason)
            if claimed is False:
                await self.send(
                    "⏳ کاربر دیگری همین حالا تحلیل ورود این سایت را آغاز کرده است؛ تا پایان آزمون صبر کن."
                )
                return await self._finish(WizardResult("paused", reason="relearning_claimed"))
        elif current_state == "relearning" and not owner and hasattr(self.manager, "mark_relearning"):
            claimed = self.manager.mark_relearning(
                self.site, owner_id=self.requester_id, reason="recover_unowned_lease"
            )
            if claimed is False:
                await self.send("⏳ تحلیل ورود این سایت در حال انجام است؛ این سایت فعلاً متوقف می‌ماند.")
                return await self._finish(WizardResult("paused", reason="relearning_claimed"))
        known = (
            self.manager.stored(self.site) is not None
            or (
                current_state == "unlearned"
                and hasattr(self.manager, "registered_profile")
                and self.manager.registered_profile(self.site) is not None
            )
        ) and not force_learn
        # If registration already analysed this custom site's public login page,
        # the wizard reuses that draft but still proves it with a real user login.
        seeded = (
            current_state == "unlearned"
            and hasattr(self.manager, "registered_profile")
            and self.manager.registered_profile(self.site) is not None
        )
        await self.send(
            f"🔎 {'در حال آماده‌سازی مسیر تحلیل‌شده' if seeded else 'در حال آماده‌سازی ورود' if known else 'در حال بررسی صفحهٔ ورود'} «{escape(self.label)}» …\n"
            f"<i>{'مسیر اولیه هنگام ثبت سایت تحلیل شده؛ اکنون ورود واقعی را آزمایش می‌کنیم.' if seeded else 'چند ثانیه' if known else 'برای اولین بار چند دقیقه طول می‌کشد؛ بعد از این برای همه سریع است'}.</i>"
        )
        self.session, self.version = self.manager.new_session(
            site=self.site,
            base_url=self.base_url,
            login_url=self.login_url,
            llm=self.llm,
            user_agent=self.user_agent,
            force_learn=force_learn,
        )
        outcome = await self.session.open()
        return await self._handle(outcome)

    # --------------------------------------------------------------- messages
    async def on_text(self, text: str, message_id: Any = None) -> WizardResult | None:
        """Called with each message of the user while the wizard is active."""
        if self.finished or self.session is None or (not self.inputs and not self.method_options):
            return None
        state = self.manager.state(self.site) if hasattr(self.manager, "state") else {}
        owner = str(state.get("relogin_owner") or "")
        if state.get("login_state") == "relearning" and owner and owner != self.requester_id:
            await self.send(
                f"⏳ مسیر ورود «{escape(self.label)}» توسط کاربر دیگری در حال بررسی است؛ "
                "این ورود متوقف شد تا نسخهٔ جدید تأیید شود."
            )
            await self.cancel()
            return WizardResult("paused", reason="relearning_by_other")
        if self.method_options:
            choice = text.strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
            selected = next(
                (item for item in self.method_options if item.id == choice),
                None,
            )
            if selected is None and choice.isdigit():
                index = int(choice) - 1
                if 0 <= index < len(self.method_options):
                    selected = self.method_options[index]
            if selected is None:
                await self.send("⚠️ شمارهٔ روش ورود معتبر نیست؛ یکی از شماره‌های فهرست را بفرست یا /cancel.")
                return None
            self.method_options = []
            await self.send(f"✅ روش «{escape(selected.label)}» انتخاب شد.")
            outcome = self.session.select_method(selected.id)
            return await self._handle(outcome)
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
        state = self.manager.state(self.site) if hasattr(self.manager, "state") else {}
        if (
            state.get("login_state") == "relearning"
            and str(state.get("relogin_owner") or "") == self.requester_id
            and hasattr(self.manager, "mark_paused")
        ):
            self.manager.mark_paused(self.site, reason="relearn_cancelled", owner_id=self.requester_id)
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
        self.manager.record(self.site, self.version, self.session, outcome, owner_id=self.requester_id)
        if outcome.status in {"need_input", "choose_method"} and outcome.path is not None:
            state = self.manager.state(self.site) if hasattr(self.manager, "state") else {}
            if state.get("login_state") == "relearning" and hasattr(self.manager, "save_pending"):
                try:
                    self.version = self.manager.save_pending(
                        self.site, outcome.path, owner_id=self.requester_id
                    )
                except Exception as exc:  # noqa: BLE001 - a route must never be shared outside its owner
                    if hasattr(self.manager, "mark_paused"):
                        self.manager.mark_paused(self.site, reason="pending_path_save_failed")
                    await self.send(
                        "⏸ مسیر ورود به‌صورت امن ذخیره نشد؛ سایت فعال نمی‌شود. "
                        f"جزئیات داخلی: {type(exc).__name__}"
                    )
                    return await self._finish(WizardResult("paused", reason="pending_save_failed"))
        if outcome.status == "structural" and outcome.path is not None:
            if self.send_hourglass is not None:
                await self.send_hourglass()
            if hasattr(self.manager, "mark_relearning"):
                claimed = self.manager.mark_relearning(
                    self.site, owner_id=self.requester_id, reason="stored_login_path_mismatch"
                )
                if claimed is False:
                    await self.send(
                        "⏳ کاربر دیگری تحلیل مسیر ورود همین سایت را آغاز کرده است؛ "
                        "این تلاش متوقف شد و مسیر برای همه غیرفعال می‌ماند."
                    )
                    return await self._finish(WizardResult("paused", reason="relearning_claimed"))
            await self.send(
                f"⏳ ساختار صفحهٔ ورود «{escape(self.label)}» با مسیر ذخیره‌شده هماهنگ نیست. "
                "فعلاً سایت برای همه متوقف شد؛ همین حالا مسیر جدید را تحلیل می‌کنم و پس از ورود موفق دوباره فعال می‌شود."
            )
            if self.session is not None:
                await self.session.close()
            self.session, self.version = self.manager.new_session(
                site=self.site,
                base_url=self.base_url,
                login_url=self.login_url,
                llm=self.llm,
                user_agent=self.user_agent,
                force_learn=True,
            )
            fresh = await self.session.open()
            if fresh.status in {"need_input", "choose_method"}:
                await self.send("✅ فرم جدید تحلیل شد؛ حالا اطلاعات لازم همین سایت را وارد کن.")
                return await self._handle(fresh)
            if fresh.status in {"captcha", "external_auth", "unsafe_form"}:
                if hasattr(self.manager, "mark_manual_only"):
                    self.manager.mark_manual_only(
                        self.site,
                        reason=f"manual_login_required:{fresh.status}",
                        owner_id=self.requester_id,
                    )
                await self.send(
                    "🔐 فرم ورود با محدودیت امنیتی روبه‌رو است (کپچا، ورود بیرونی یا مقصد فرم ناامن). "
                    "این محدودیت را دور نمی‌زنیم و رمز را به مقصد دیگری نمی‌فرستیم؛ "
                    "ورود خودکار برای همه متوقف شد و فقط اتصال نشست شخصی پس از ورود دستی مجاز است."
                )
                return await self._finish(WizardResult("fallback", reason=fresh.status))
            if hasattr(self.manager, "mark_paused"):
                self.manager.mark_paused(
                    self.site,
                    reason=f"relearn_failed:{fresh.status}",
                    owner_id=self.requester_id,
                )
            await self.send(
                f"❌ تحلیل دوبارهٔ مسیر ورود «{escape(self.label)}» کامل نشد. "
                "سایت برای همه غیرفعال می‌ماند تا مسیر جدید با ورود موفق تأیید شود. "
                "کپچا یا خطای شبکه به‌معنی اشتباه بودن رمز نیست."
            )
            return await self._finish(WizardResult("paused", reason=fresh.status))
        if outcome.status == "choose_method":
            self.method_options = list(outcome.options)
            lines = [
                f"🔐 <b>روش‌های ورود شناسایی‌شده برای «{escape(self.label)}»</b>",
                "یکی از روش‌های زیر را انتخاب کن:",
            ]
            for index, option in enumerate(self.method_options, 1):
                description = f" — {escape(option.description)}" if option.description else ""
                lines.append(f"{index}) <b>{escape(option.label)}</b>{description}")
                kinds = {item.kind for phase in option.phases for item in phase.inputs}
                if "password" in kinds and "otp" in kinds:
                    security = "نیازمند گذرواژه و کد یک‌بارمصرف؛ هر دو فقط برای همین ورود مصرف می‌شوند."
                elif "password" in kinds:
                    security = "گذرواژه فقط در مرورگر ایزوله برای همین ورود مصرف می‌شود."
                elif "otp" in kinds:
                    security = "این روش به کد یک‌بارمصرف وابسته است؛ کد فقط برای همین نشست مصرف می‌شود."
                else:
                    security = "این روش فقط شناسه یا اطلاعات غیررمزیِ نمایش‌داده‌شده را می‌خواهد."
                lines.append(f"   🔒 {security}")
            lines.append("شمارهٔ روش را بفرست؛ برای لغو /cancel.")
            lines.append(
                "🔒 امنیت: رمز و کد یک‌بارمصرف فقط در مرورگر ایزوله وارد می‌شوند و در مسیر مشترک ذخیره نمی‌شوند؛ "
                "مسیر مشترک فقط مراحل و انتخابگرهای بدون اطلاعات حساب را نگه می‌دارد."
            )
            await self.send("\n".join(lines))
            return None
        if outcome.status == "need_input":
            self.inputs, self.values = outcome.inputs, []
            if outcome.user_note:
                await self.send(f"ℹ️ {escape(outcome.user_note)}")
            if any(item.secret for item in self.inputs):
                await self.send(
                    "🔒 اطلاعات ورود فقط در حافظهٔ همین نشست مرورگر مصرف می‌شوند؛ "
                    "پیام ورودی پس از دریافت پاک می‌شود و مقدار آن وارد مسیر مشترک سایت نمی‌شود."
                )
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
        if outcome.status in {"captcha", "external_auth", "unsafe_form"}:
            try:
                from .. import obs

                obs.event(
                    "login_blocked", site=self.site, status=outcome.status, detail=str(outcome.message)[:240]
                )
            except Exception:  # noqa: BLE001
                pass
        reasons = {
            "captcha": "این سایت کپچا دارد؛ ربات آن را دور نمی‌زند.",
            "external_auth": f"ورود به دامنه یا سرویس بیرونی وابسته است: {escape(outcome.message)}",
            "unsafe_form": f"فرم ورود از نظر امنیتی تأیید نشد: {escape(outcome.message)}",
            "structural": "ساختار صفحهٔ ورود تغییر کرده و مسیر دوباره بررسی می‌شود.",
            "transient": f"الان به صفحهٔ ورود دسترسی نداشتم ({escape(outcome.message)}).",
        }
        await self.send(
            "⚠️ "
            + reasons.get(outcome.status, f"ورود خودکار نشد: {escape(outcome.message)}")
            + "\nاگر ورود به کپچا یا سرویس بیرونی وابسته است، پس از ورود دستی فقط نشست همین سایت را متصل کن؛ "
            "این کار مسیر خودکار ورود را تأیید نمی‌کند."
        )
        return await self._finish(WizardResult("fallback", reason=outcome.status))
