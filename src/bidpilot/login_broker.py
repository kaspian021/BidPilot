"""Open a real login page for one user and wait for the site's signed-in page.

The bot never reads, types or stores a password, a one-time code or a phone
number. It watches site-owned authenticated DOM evidence and, for token sites,
the active page's live ``localStorage``. Browser storage is saved only after
that evidence proves a successful login.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urljoin, urlsplit

from . import sessions
from .sources.site_api import SiteProfile

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 300
DEFAULT_POLL_SECONDS = 2.0


class LoginWindowClosedError(RuntimeError):
    """The user closed the login window before the site confirmed a session."""


class LoginPage(Protocol):
    """The small part of a browser page this broker needs."""

    async def goto(self, url: str) -> None: ...

    async def content(self) -> str: ...

    async def storage_state(self) -> dict[str, Any]: ...

    async def wait(self, seconds: float) -> None: ...

    async def close(self) -> None: ...


@dataclass(frozen=True)
class LoginSession:
    """What one finished login produced. Holds secrets: never log it."""

    site: str
    user_id: str
    auth_mode: str
    cookie_header: str = field(repr=False)
    token: str | None = field(default=None, repr=False)
    storage_path: str = ""
    waited_seconds: float = 0.0

    @property
    def has_token(self) -> bool:
        return bool(self.token)

    def summary(self) -> str:
        """Secret-free one-liner for the user."""
        kind = "توکن" if self.has_token else "کوکی"
        return f"{self.site}: {kind} نشست ذخیره شد (کاربر {self.user_id})"


def _absolute(base_url: str, path: str) -> str:
    text = str(path or "").strip()
    if text.startswith(("http://", "https://", "file://")):
        return text
    return urljoin(str(base_url).rstrip("/") + "/", text.lstrip("/"))


def _is_closed_error(exc: BaseException) -> bool:
    text = str(exc).casefold()
    return any(
        marker in text
        for marker in (
            "target page, context or browser has been closed",
            "browser has been closed",
            "context has been closed",
            "page has been closed",
            "target closed",
            "browser closed",
        )
    )


async def _page_is_closed(page: LoginPage) -> bool:
    value = getattr(page, "is_closed", False)
    try:
        if callable(value):
            value = value()
        if hasattr(value, "__await__"):
            value = await value
        return bool(value)
    except Exception:  # noqa: BLE001 - invalid handles are treated as closed
        return True


async def _page_snapshot(page: LoginPage) -> tuple[str, dict[str, Any]]:
    """Read DOM and state together when the page implementation supports it."""
    snapshot = getattr(page, "snapshot", None)
    if callable(snapshot):
        value = snapshot()
        if hasattr(value, "__await__"):
            value = await value
        html, state = value
        return str(html or ""), dict(state or {})
    # Compatibility with small test pages and older LoginPage implementations.
    html = await page.content()
    state = await page.storage_state()
    return str(html or ""), dict(state or {})


class PlaywrightLoginPage:
    """A headed Chromium window that follows the newest live tab or popup."""

    def __init__(self, playwright: Any, *, headed: bool) -> None:
        self._playwright = playwright
        self._chromium = playwright.chromium
        self._headed = headed
        self._browser: Any | None = None
        self._context: Any | None = None
        self._page: Any | None = None

    async def goto(self, url: str) -> None:
        self._browser = await self._chromium.launch(headless=not self._headed)
        self._context = await self._browser.new_context()
        self._page = await self._context.new_page()
        await self._page.goto(url, wait_until="domcontentloaded")

    def _active_page(self) -> Any:
        if self._context is None:
            raise LoginWindowClosedError("پنجرهٔ ورود بسته شده است.")
        try:
            pages = list(self._context.pages)
        except Exception as exc:  # noqa: BLE001 - closed context invalidates handles
            raise LoginWindowClosedError("پنجرهٔ ورود بسته شده است.") from exc
        for page in reversed(pages):
            try:
                if not page.is_closed():
                    return page
            except Exception:  # noqa: BLE001
                continue
        raise LoginWindowClosedError("پنجرهٔ ورود بسته شده است.")

    def is_closed(self) -> bool:
        if self._browser is None or self._context is None:
            return True
        try:
            if not self._browser.is_connected():
                return True
            return not any(not page.is_closed() for page in self._context.pages)
        except Exception:  # noqa: BLE001 - invalid browser handles count as closed
            return True

    async def snapshot(self) -> tuple[str, dict[str, Any]]:
        """Read DOM and live localStorage from the same newest page."""
        page = self._active_page()
        html = await page.content()
        state = await self._context.storage_state()
        current_url = str(page.url or "")
        parsed = urlsplit(current_url)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            origin = f"{parsed.scheme}://{parsed.netloc}"
            local_items = await page.evaluate(
                "() => Object.entries(window.localStorage).map(([name, value]) => ({name, value}))"
            )
            origins = list(state.get("origins") or [])
            found = next((item for item in origins if item.get("origin") == origin), None)
            if found is None:
                found = {"origin": origin, "localStorage": []}
                origins.append(found)
            found["localStorage"] = list(local_items or [])
            state["origins"] = origins
        return str(html or ""), dict(state or {})

    async def content(self) -> str:
        return (await self.snapshot())[0]

    async def storage_state(self) -> dict[str, Any]:
        return (await self.snapshot())[1]

    async def wait(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))

    async def close(self) -> None:
        # Attempt every cleanup even when an earlier handle was already closed.
        for resource, method in (
            (self._context, "close"),
            (self._browser, "close"),
            (self._playwright, "stop"),
        ):
            if resource is None:
                continue
            try:
                await getattr(resource, method)()
            except Exception:  # noqa: BLE001 - one failed close must not leak the others
                log.debug("[LOGIN] browser cleanup failed (%s)", method, exc_info=True)
        self._context = None
        self._browser = None
        self._page = None
        self._playwright = None


async def _playwright_page(url: str, headed: bool) -> PlaywrightLoginPage:
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise RuntimeError(
            "برای ورود مرورگری، Playwright نصب نیست: pip install 'bidpilot[browser]' "
            "و سپس python -m playwright install chromium"
        ) from exc
    playwright = await async_playwright().start()
    page = PlaywrightLoginPage(playwright, headed=headed)
    try:
        await page.goto(url)
    except Exception:
        await page.close()
        raise
    return page


PageFactory = Callable[[str, bool], Awaitable[LoginPage]]


@dataclass
class LoginBroker:
    """Open one site's login page and wait for its signed-in evidence."""

    profile: SiteProfile
    base_url: str
    login_url: str
    settings: dict[str, Any] = field(default_factory=dict)
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    poll_seconds: float = DEFAULT_POLL_SECONDS
    headed: bool = True
    user_id: str = sessions.DEFAULT_USER_ID
    session_root: Path | None = None
    page_factory: PageFactory | None = None

    @property
    def site(self) -> str:
        return str(self.profile.name or "").strip().lower()

    @property
    def auth_mode(self) -> str:
        return str(self.profile.auth.mode or "cookie").strip().lower()

    def login_target(self) -> str:
        return _absolute(self.base_url, self.login_url)

    def signed_in(self, html: str, state: dict[str, Any]) -> bool:
        """The site's own evidence: token in localStorage, or its session.py markers."""
        if self.auth_mode == "bearer_local_storage":
            key = self.profile.auth.local_storage_key
            return bool(key) and bool(sessions.local_storage_value(state, key))
        try:
            verdict = self.profile.session_state(html, self.settings)
        except Exception:  # noqa: BLE001 - a broken parser is not positive evidence
            log.debug("[LOGIN] %s: session evidence failed", self.site, exc_info=True)
            return False
        return str(verdict.get("state") or "") == "logged_in"

    async def open_and_wait(
        self, *, page: LoginPage | None = None, clock: Callable[[], float] = time.monotonic
    ) -> LoginSession | None:
        """Poll live browser evidence until login, user close, or timeout."""
        login_page = page
        if login_page is None:
            factory: PageFactory = self.page_factory or _playwright_page
            login_page = await factory(self.login_target(), self.headed)
        started = clock()
        try:
            while True:
                if await _page_is_closed(login_page):
                    raise LoginWindowClosedError("پنجرهٔ ورود بسته شده است.")
                try:
                    html, state = await _page_snapshot(login_page)
                except LoginWindowClosedError:
                    raise
                except Exception as exc:  # noqa: BLE001 - navigation may stale page handles
                    if _is_closed_error(exc) or await _page_is_closed(login_page):
                        raise LoginWindowClosedError("پنجرهٔ ورود بسته شده است.") from exc
                    log.debug("[LOGIN] %s: page changed during auth check; retrying", self.site)
                    html, state = "", {}

                if (html or state) and self.signed_in(html, state):
                    path = self._save(state)
                    return LoginSession(
                        site=self.site,
                        user_id=sessions.user_key(self.user_id),
                        auth_mode=self.auth_mode,
                        cookie_header=sessions.cookie_header(state, self.base_url),
                        token=sessions.local_storage_value(state, self.profile.auth.local_storage_key)
                        or None,
                        storage_path=str(path),
                        waited_seconds=round(clock() - started, 3),
                    )

                elapsed = clock() - started
                if elapsed >= self.timeout_seconds:
                    log.info(
                        "[LOGIN] site=%s user=%s result=timeout after=%.0fs",
                        self.site,
                        sessions.user_key(self.user_id),
                        elapsed,
                    )
                    return None
                await login_page.wait(min(self.poll_seconds, self.timeout_seconds - elapsed))
        finally:
            try:
                await login_page.close()
            except Exception:  # noqa: BLE001 - closing must never hide the result
                log.debug("[LOGIN] close failed", exc_info=True)

    def _save(self, state: dict[str, Any]) -> Path:
        if not self.site:
            raise ValueError("a login broker needs a site name")
        path = sessions.write_storage_state(self.site, self.user_id, state, root=self.session_root)
        log.info(
            "[LOGIN] site=%s user=%s result=signed_in saved=%s",
            self.site,
            sessions.user_key(self.user_id),
            path.name,
        )
        return path


__all__ = [
    "DEFAULT_POLL_SECONDS",
    "DEFAULT_TIMEOUT_SECONDS",
    "LoginBroker",
    "LoginPage",
    "LoginSession",
    "LoginWindowClosedError",
    "PlaywrightLoginPage",
]
