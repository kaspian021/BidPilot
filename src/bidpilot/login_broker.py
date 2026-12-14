"""Open a real login page for one user and wait for the site's signed-in page.

The bot never reads, types or stores a password, a one-time code or a phone
number. It opens the site's own login page in a real browser on the host
machine; the user signs in himself. The broker only watches for the evidence
each site already defines in ``session.py`` (or, for a token site, the token in
``localStorage``), then saves the browser storage state and closes the browser.

This is the v1: a window on the host. A later version can stream the same
browser to the user's phone; the interface stays ``LoginBroker.open_and_wait``
and no site folder changes.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urljoin

from . import sessions
from .sources.site_api import SiteProfile

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 300
DEFAULT_POLL_SECONDS = 2.0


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
    if text.startswith(("http://", "https://")):
        return text
    return urljoin(str(base_url).rstrip("/") + "/", text.lstrip("/"))


class PlaywrightLoginPage:
    """A headed Chromium window on the host machine (v1)."""

    def __init__(self, chromium: Any, *, base_url: str, headed: bool) -> None:
        self._chromium = chromium
        self._base_url = base_url
        self._headed = headed

    async def goto(self, url: str) -> None:
        self._browser = await self._chromium.launch(headless=not self._headed)
        self._context = await self._browser.new_context()
        self._page = await self._context.new_page()
        await self._page.goto(url, wait_until="domcontentloaded")

    async def content(self) -> str:
        return await self._page.content()

    async def storage_state(self) -> dict[str, Any]:
        return await self._context.storage_state()

    async def wait(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))

    async def close(self) -> None:
        try:
            await self._context.close()
        finally:
            await self._browser.close()


async def _playwright_page(url: str, headed: bool) -> PlaywrightLoginPage:
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise RuntimeError(
            "برای ورود مرورگری، Playwright نصب نیست: pip install 'bidpilot[browser]' "
            "و سپس python -m playwright install chromium"
        ) from exc
    playwright = await async_playwright().start()
    page = PlaywrightLoginPage(playwright.chromium, base_url=url, headed=headed)
    await page.goto(url)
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
        except Exception:  # noqa: BLE001 - treat a broken parser as "not yet"
            log.debug("[LOGIN] %s: session evidence failed", self.site, exc_info=True)
            return False
        return str(verdict.get("state") or "") == "logged_in"

    async def open_and_wait(
        self, *, page: LoginPage | None = None, clock: Callable[[], float] = time.monotonic
    ) -> LoginSession | None:
        """Open the login page and poll until signed in or the time is up."""
        login_page = page
        if login_page is None:
            factory: PageFactory = self.page_factory or _playwright_page
            login_page = await factory(self.login_target(), self.headed)
        started = clock()
        try:
            while True:
                state = await login_page.storage_state()
                html = await login_page.content()
                if self.signed_in(html, state):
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
    "PlaywrightLoginPage",
]
