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
SendOptions = Callable[[str, dict[str, Any]], Awaitable[Any]]


@dataclass(frozen=True)
class _CookieMethodOption:
    id: str = "cookie_session"
    label: str = "اتصال با کوکی / نشست موجود"
    description: str = "استفاده از نشست فعلی حساب؛ اعتبار آن جداگانه بررسی می‌شود"


def _user_facing_failure(status: str) -> str:
    """Return a short action-oriented Telegram message without internal diagnostics."""
    return {
        "captcha": (
            "برای ورود به این سایت تأیید انسانی لازم است. پس از ورود مستقیم به سایت، "
            "نشست شخصی را از /market متصل کن."
        ),
        "external_auth": (
            "ورود خودکار این سایت به سرویس هویت بیرونی وابسته است. پس از ورود در خود سایت، "
            "نشست شخصی را از /market متصل کن."
        ),
        "unsafe_form": (
            "سایت تلاش کرد اطلاعات ورود را از طریق نشانی URL ارسال کند یا فرم مقصد امنی نداشت؛ "
            "BidPilot برای جلوگیری از نشت اطلاعات، درخواست را متوقف کرد. پس از ورود مستقیم به سایت، "
            "نشست شخصی را از /market متصل کن."
        ),
        "structural": "صفحهٔ ورود تغییر کرده و ورود خودکار فعلاً متوقف شده است. بعداً دوباره /market را اجرا کن.",
        "transient": "بررسی ورود موقتاً کامل نشد. کمی بعد دوباره از /market تلاش کن.",
        "failed": "ورود خودکار برای این سایت فعلاً آماده نیست. بعداً دوباره /market را اجرا کن.",
    }.get(status, "ورود خودکار انجام نشد. بعداً دوباره /market را اجرا کن.")


@dataclass
class WizardResult:
    #: ok | fallback | cancelled
    status: str
    cookie_header: str = ""
    reason: str = ""
    #: Bearer JWT captured from the site's own API request (empty when none)
    api_token: str = ""
    api_token_expires_at: int = 0


@dataclass
class LoginWizard:
    site: str
    label: str
    base_url: str
    login_url: str
    manager: LoginPathManager
    send: Send
    delete_message: Callable[[Any], Awaitable[Any]]
    send_options: SendOptions | None = None
    send_hourglass: Callable[[], Awaitable[Any]] | None = None
    llm: Any | None = None
    user_agent: str = ""
    requester_id: str = ""
    session: LoginSession | None = None
    version: int | None = None
    inputs: list[LoginInput] = field(default_factory=list)
    method_options: list[Any] = field(default_factory=list)
    values: list[str] = field(default_factory=list)
    bad_attempts: int = 0
    invalid_attempts: int = 0
    method_lease_claimed: bool = False
    finished: bool = False

    # ------------------------------------------------------------------ start
    async def start(self) -> WizardResult | None:
        """Open the current login page and inspect its visible form without an LLM."""
        await self.send(f"🔎 در حال باز کردن صفحهٔ ورود «{escape(self.label)}»…")
        self.session, self.version = self.manager.new_session(
            site=self.site,
            base_url=self.base_url,
            login_url=self.login_url,
            llm=None,
            user_agent=self.user_agent,
            force_learn=False,
            catalog_mode=True,
        )
        outcome = await self.session.open()
        return await self._handle(outcome)

    def _event(self, name: str, level: int, **fields: Any) -> None:
        """Emit privacy-safe login interaction telemetry."""
        try:
            from .. import obs

            obs.event(name, level, site=self.site, **fields)
        except Exception:  # noqa: BLE001 - diagnostics must never affect login
            pass

    # --------------------------------------------------------------- messages
    async def on_text(self, text: str, message_id: Any = None) -> WizardResult | None:
        """Called with each message of the user while the wizard is active."""
        if self.finished or self.session is None or (not self.inputs and not self.method_options):
            return None
        state = (
            self.manager.state(self.site)
            if not getattr(self.session, "catalog_mode", False) and hasattr(self.manager, "state")
            else {}
        )
        owner = str(state.get("relogin_owner") or "")
        if state.get("login_state") == "relearning" and owner and owner != self.requester_id:
            await self.send(
                f"⏳ مسیر ورود «{escape(self.label)}» توسط کاربر دیگری در حال بررسی است؛ "
                "این ورود متوقف شد تا نسخهٔ جدید تأیید شود."
            )
            await self.cancel()
            return WizardResult("paused", reason="relearning_by_other")
        if self.method_options:
            if bool(getattr(self.session, "expired", False)):
                self._event(
                    "login_input_rejected",
                    logging.WARNING,
                    input_kind="method_selection",
                    reason="session_expired",
                )
                await self.send("⌛ زمان انتخاب روش ورود تمام شد؛ لطفاً /market را دوباره اجرا کن.")
                return await self._finish(WizardResult("fallback", reason="transient"))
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
                await self.send("⚠️ این انتخاب معتبر نیست؛ از دکمه‌های روش ورود استفاده کن یا /cancel.")
                return None
            if selected.id == "cookie_session":
                self.method_options = []
                return await self._finish(WizardResult("fallback", reason="manual_cookie"))
            catalog_mode = getattr(self.session, "catalog_mode", False)
            # The adaptive flow does not persist method-level route states or
            # acquire a global learning lease. Every attempt inspects its own
            # live page, so users can connect the same site concurrently.
            self.method_options = []
            await self.send(f"✅ روش «{escape(selected.label)}» انتخاب شد.")
            if catalog_mode:
                outcome = await self.session.select_catalog_method(selected.id)
                self.version = getattr(self.session, "selected_version", None)
            else:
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
        input_index = len(self.values)
        self._event(
            "login_input_received",
            logging.INFO,
            phase=int(getattr(self.session, "phase", 0)),
            input_index=input_index,
            input_kind=current.kind,
            message_id_present=message_id is not None,
        )
        if bool(getattr(self.session, "expired", False)):
            self._event(
                "login_input_rejected",
                logging.WARNING,
                phase=int(getattr(self.session, "phase", 0)),
                input_index=input_index,
                input_kind=current.kind,
                reason="session_expired",
            )
            await self.send(
                "⌛ مهلت ورود تمام شده؛ برای جلوگیری از استفاده از نشست منقضی، دوباره /market را اجرا کن."
            )
            return await self._finish(WizardResult("fallback", reason="transient"))
        renew_deadline = getattr(self.session, "touch_deadline", None)
        if callable(renew_deadline):
            renew_deadline()
        self.values.append(value)
        if len(self.values) < len(self.inputs):
            await self._ask_next()
            return None
        values, self.values = self.values, []
        await self.send("⏳ در حال ورود …")
        outcome = await self.session.submit(values)
        return await self._handle(outcome)

    def _release_method_lease(self, reason: str, *, status: str | None = None) -> None:
        if self.method_lease_claimed and self.session is not None and self.session.selected_method_id:
            self.manager.release_method_learning(
                self.site,
                self.session.selected_method_id,
                owner_id=self.requester_id,
                reason=reason,
                status=status,
            )
            self.method_lease_claimed = False

    async def cancel(self) -> None:
        self.finished = True
        state = self.manager.state(self.site) if hasattr(self.manager, "state") else {}
        if (
            state.get("login_state") == "relearning"
            and str(state.get("relogin_owner") or "") == self.requester_id
            and hasattr(self.manager, "mark_paused")
        ):
            self.manager.mark_paused(self.site, reason="relearn_cancelled", owner_id=self.requester_id)
        self._release_method_lease("user_cancelled")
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
        self._event(
            "login_input_prompt_sent",
            logging.INFO,
            phase=int(getattr(self.session, "phase", 0)),
            input_index=len(self.values),
            input_kind=item.kind,
        )

    async def _finish(self, result: WizardResult) -> WizardResult:
        self.finished = True
        try:
            from .. import obs

            obs.event(
                "login_wizard_finished",
                logging.INFO if result.status == "ok" else logging.WARNING,
                site=self.site,
                result_status=result.status,
                reason_code=result.reason
                if result.reason
                in {
                    "ok",
                    "cancelled",
                    "bad_login",
                    "invalid_input",
                    "captcha",
                    "external_auth",
                    "unsafe_form",
                    "structural",
                    "transient",
                    "failed",
                    "snapshot_empty",
                }
                else "",
                phase=self.session.phase if self.session is not None else -1,
            )
        except Exception:  # noqa: BLE001
            pass
        if result.status != "ok":
            self._release_method_lease(
                result.reason or result.status,
                status="paused" if getattr(self.session, "selected_version", None) is not None else None,
            )
        if self.session is not None:
            await self.session.close()
        return result

    async def _handle(self, outcome: LoginOutcome) -> WizardResult | None:
        assert self.session is not None
        if not getattr(self.session, "catalog_mode", False):
            self.manager.record(self.site, self.version, self.session, outcome, owner_id=self.requester_id)
        # Adaptive login routes are intentionally ephemeral: no site-wide
        # selectors, catalogue snapshots or per-method route files are persisted.
        try:
            from .. import obs

            obs.event(
                "login_wizard_outcome",
                logging.INFO if outcome.status in {"need_input", "choose_method", "ok"} else logging.WARNING,
                site=self.site,
                status=outcome.status,
                phase=self.session.phase,
                input_count=len(outcome.inputs),
                has_path=outcome.path is not None,
                has_cookie=bool(outcome.cookie_header),
            )
        except Exception:  # noqa: BLE001
            pass
        if (
            not getattr(self.session, "catalog_mode", False)
            and outcome.status in {"need_input", "choose_method"}
            and outcome.path is not None
        ):
            state = self.manager.state(self.site) if hasattr(self.manager, "state") else {}
            if state.get("login_state") == "relearning" and hasattr(self.manager, "save_pending"):
                try:
                    self.version = self.manager.save_pending(
                        self.site, outcome.path, owner_id=self.requester_id
                    )
                except Exception as exc:  # noqa: BLE001 - a route must never be shared outside its owner
                    if hasattr(self.manager, "mark_paused"):
                        self.manager.mark_paused(self.site, reason="pending_path_save_failed")
                    try:
                        from .. import obs

                        obs.event(
                            "login_pending_path_save_failed",
                            logging.ERROR,
                            site=self.site,
                            error_type=type(exc).__name__,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    await self.send(
                        "⏸ اتصال ورود ذخیره نشد و سایت برای امنیت متوقف می‌ماند. "
                        "بعداً دوباره از /market تلاش کن."
                    )
                    return await self._finish(WizardResult("paused", reason="pending_save_failed"))
        if (
            outcome.status == "structural"
            and outcome.path is not None
            and not getattr(self.session, "catalog_mode", False)
            and getattr(self.session, "selected_method_id", "")
        ):
            if not self.method_lease_claimed:
                claimed = self.manager.claim_method_learning(
                    self.site,
                    getattr(self.session, "selected_method_id", ""),
                    owner_id=self.requester_id,
                    reason="verified_route_structure_changed",
                )
                if not claimed:
                    await self.send(
                        "⏳ مسیر این روش اکنون توسط کاربر دیگری به‌روزرسانی می‌شود؛ "
                        "سایر روش‌های این سایت تحت تأثیر نیستند."
                    )
                    return await self._finish(WizardResult("paused", reason="method_relearning_by_other"))
                self.method_lease_claimed = True
            if self.send_hourglass is not None:
                await self.send_hourglass()
            await self.send(
                f"⏳ مسیر روش «{escape(self.session.selected_method_id)}» تغییر کرده است؛ "
                "فقط همین روش را دوباره تحلیل می‌کنم."
            )
            fresh = await self.session.select_catalog_method(
                getattr(self.session, "selected_method_id", ""), force_learn=True
            )
            if fresh.status == "need_input":
                self.version = None
                return await self._handle(fresh)
            return await self._finish(WizardResult("fallback", reason=fresh.status))
        if (
            outcome.status == "structural"
            and outcome.path is not None
            and not getattr(self.session, "catalog_mode", False)
        ):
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
                f"⏳ ورود خودکار «{escape(self.label)}» نیاز به به‌روزرسانی دارد. "
                "فعلاً استفاده از این سایت متوقف است؛ دوباره مسیر ورود را بررسی می‌کنم."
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
                    "🔐 ورود خودکار برای این سایت در دسترس نیست. پس از ورود مستقیم به سایت، "
                    "می‌توانی نشست شخصی همان سایت را از /market متصل کنی."
                )
                return await self._finish(WizardResult("fallback", reason=fresh.status))
            if hasattr(self.manager, "mark_paused"):
                self.manager.mark_paused(
                    self.site,
                    reason=f"relearn_failed:{fresh.status}",
                    owner_id=self.requester_id,
                )
            await self.send(
                f"⏸ اتصال خودکار «{escape(self.label)}» هنوز آماده نیست. "
                "این سایت موقتاً متوقف می‌ماند؛ کمی بعد دوباره از /market تلاش کن."
            )
            return await self._finish(WizardResult("paused", reason=fresh.status))
        if outcome.status == "choose_method":
            renew_deadline = getattr(self.session, "touch_deadline", None)
            if callable(renew_deadline):
                renew_deadline()
            self.method_options = list(outcome.options)
            if getattr(self.session, "catalog_mode", False):
                self.method_options.append(_CookieMethodOption())
            lines = [
                f"🔐 <b>روش‌های ورود شناسایی‌شده برای «{escape(self.label)}»</b>",
                "روش‌ها از فرم زنده همین صفحه تشخیص داده شده‌اند. یکی را انتخاب کن:",
            ]
            recommended_id = (
                self.session.catalog.recommended_method_id
                if getattr(self.session, "catalog_mode", False) and self.session.catalog is not None
                else ""
            )
            keyboard: list[list[dict[str, str]]] = []
            for option in self.method_options:
                description = f" — {escape(option.description)}" if option.description else ""
                recommended = "  ⭐ <b>پیشنهادی</b>" if option.id == recommended_id else ""
                availability = ""
                lines.append(f"<b>{escape(option.label)}</b>{recommended}{description}{availability}")
                keyboard.append(
                    [
                        {
                            "text": ("⭐ " if option.id == recommended_id else "") + str(option.label),
                            "callback_data": f"login-method:{option.id}",
                        }
                    ]
                )
            if recommended_id and self.session.catalog and self.session.catalog.recommendation_reason:
                lines.append(f"⭐ دلیل پیشنهاد: {escape(self.session.catalog.recommendation_reason)}")
            lines.append("برای انتخاب، روی دکمهٔ روش موردنظر بزن؛ برای لغو /cancel.")
            lines.append(
                "پس از انتخاب، همان فرم با قواعد محلی بررسی می‌شود؛ هیچ رمز یا نشست کاربری در مسیر مشترک سایت ذخیره نمی‌شود."
            )
            if self.send_options is not None:
                await self.send_options("\n".join(lines), {"inline_keyboard": keyboard})
            else:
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
                f"✅ مرورگر مرحلهٔ فرم ورود «{escape(self.label)}» را تکمیل‌شده تشخیص داد.\n"
                "<i>این هنوز تأیید نهایی حساب نیست؛ اعتبار نشست شخصی با آداپتور همین سایت بررسی می‌شود و هیچ نشست مشترکی برای کاربران ذخیره نمی‌شود.</i>"
            )
            return await self._finish(
                WizardResult(
                    "ok",
                    cookie_header=outcome.cookie_header,
                    api_token=outcome.api_token,
                    api_token_expires_at=outcome.api_token_expires_at,
                )
            )
        if outcome.status == "bad_login":
            self.bad_attempts += 1
            if self.bad_attempts >= MAX_BAD_ATTEMPTS:
                return await self._finish(WizardResult("fallback", reason="bad_login"))
            await self.send("❌ سایت اطلاعات ورود را نپذیرفت. اطلاعات را بررسی کن و دوباره بفرست.")
            self.inputs, self.values = outcome.inputs or self.inputs, []
            await self._ask_next()
            return None
        if outcome.status == "invalid_input":
            self.invalid_attempts += 1
            if self.invalid_attempts >= MAX_BAD_ATTEMPTS:
                return await self._finish(WizardResult("fallback", reason="invalid_input"))
            lines = [
                "⚠️ سایت دکمهٔ ورود را فعال نکرد؛ یعنی مقدار واردشده از نظر خود سایت معتبر نیست و چیزی ارسال نشد."
            ]
            if outcome.message:
                lines.append(f"پیام خود سایت: «{escape(outcome.message)}»")
            if outcome.user_note:
                lines.append(escape(outcome.user_note))
            lines.append("لطفاً دوباره بفرست.")
            await self.send("\n".join(lines))
            self.inputs, self.values = outcome.inputs or self.inputs, []
            await self._ask_next()
            return None
        if outcome.status in {"captcha", "external_auth", "unsafe_form"}:
            try:
                from .. import obs

                obs.event(
                    "login_blocked",
                    logging.WARNING,
                    site=self.site,
                    status=outcome.status,
                    reason_category=outcome.status,
                )
            except Exception:  # noqa: BLE001
                pass
        try:
            from .. import obs

            obs.event(
                "login_wizard_user_notice",
                logging.INFO,
                site=self.site,
                status=outcome.status,
                notice_code=outcome.status
                if outcome.status
                in {
                    "captcha",
                    "external_auth",
                    "unsafe_form",
                    "structural",
                    "transient",
                    "failed",
                }
                else "generic",
            )
        except Exception:  # noqa: BLE001
            pass
        # The bot's completion handler sends the single user-facing action message.
        # This layer records diagnostics only and never forwards internal error details.
        return await self._finish(WizardResult("fallback", reason=outcome.status))
