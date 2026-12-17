"""Open a real login page for one user and wait for the site's signed-in page.

The bot never reads, types or stores a password, a one-time code or a phone
number. It opens the site's own login page in a real browser on the host
machine; the user signs in himself. The broker polls that same live page about
every two seconds and decides only from its own evidence: the DOM markers each
site already defines in ``session.py`` and, for a token site, the token read
out of the page's own ``localStorage`` through ``page.evaluate``. The moment
the evidence appears the browser storage state is saved for this user and
site, the window is closed in a ``finally`` and the flow continues. On
timeout — or when the user closes the window himself — everything is closed
and nothing at all is saved.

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
from urllib.parse import urljoin, urlsplit

from . import login_log, sessions
from .jwt_token import decode_jwt
from .sources.site_api import SiteProfile

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 300
DEFAULT_POLL_SECONDS = 2.0

#: secret-free reasons for why the wait ended (``LoginBroker.reason``)
WAIT_SIGNED_IN = "signed_in"
WAIT_TIMEOUT = "timeout"
WAIT_WINDOW_CLOSED = "window_closed"


class LoginPage(Protocol):
    """The small part of a browser page this broker needs.

    Two optional methods are used when the page provides them: ``is_closed``
    (the user closed the window) and ``local_storage(key)`` (the site's token
    read from the live page itself). Neither a cookie value nor a token is
    ever logged, whatever happens here.
    """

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


#: Baseline not captured yet for the session-cookie comparison.
_COOKIE_UNSET = object()


def _check_path_hit(url: str, settings: Any) -> bool:
    """True when ``url`` sits under the site's configured ``check_path``.

    Diagnostic only — the verdict itself never trusts the URL. It tells us
    from the log whether the browser actually reached the authed area
    (e.g. /dashboard) while the DOM evidence stayed ``logged_out``.
    """
    try:
        auth = settings.get("auth") if isinstance(settings, dict) else None
        if not isinstance(auth, dict):
            return False
        check = str(auth.get("check_path") or "").strip().casefold().rstrip("/")
        if not check or check == "/":
            return False
        path = urlsplit(url or "").path.casefold().rstrip("/")
        return bool(path) and (path == check or path.startswith(check + "/"))
    except Exception:  # noqa: BLE001 - diagnostics never break the poll
        return False


class PlaywrightLoginPage:
    """A headed Chromium window on the host machine (v1).

    Every read goes through the *newest open page* of the context, so a popup
    or an OAuth tab that the site opened is checked too, and a page that died
    mid-navigation is skipped instead of crashing the wait.
    """

    def __init__(self, chromium: Any, *, base_url: str, headed: bool, playwright: Any = None) -> None:
        self._chromium = chromium
        self._playwright = playwright
        self._base_url = base_url
        self._headed = headed
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._api_hosts: set[str] = set()
        self._api_token: str = ""

    def watch_api(self, hosts: list[str]) -> None:
        """Remember the Bearer token the site's own JavaScript sends to its API.

        Sites such as Ponisha keep the login in memory (the cookie is an encrypted
        blob), so neither the DOM nor localStorage shows it. What always shows it
        is the first successful API request after sign-in: its ``Authorization``
        header. Only requests to the site's own hosts that the site ANSWERED
        successfully are considered, so a guest (no header) or a dead token (401)
        never counts. The token is kept in memory only and is never logged.
        """
        self._api_hosts = {str(h).strip().lower() for h in hosts if str(h or "").strip()}
        if self._context is not None and self._api_hosts:
            self._context.on("response", self._on_response)

    def _on_response(self, response: Any) -> None:
        try:
            if int(response.status) >= 400:
                return
            request = response.request
            host = (urlsplit(request.url).hostname or "").lower()
            if host not in self._api_hosts:
                return
            header = str((request.headers or {}).get("authorization") or "").strip()
            if header.lower().startswith("bearer ") and header[7:].strip():
                self._api_token = header[7:].strip()
        except Exception:  # noqa: BLE001 - observation must never break the page
            return

    def captured_token(self) -> str | None:
        """The Bearer token seen on a successful API call (``None`` for a guest)."""
        return self._api_token or None

    async def goto(self, url: str) -> None:
        safe = login_log.safe_url(url)
        started = time.monotonic()
        login_log.step("browser_launch_start", url=safe, headed=self._headed)
        self._browser = await self._chromium.launch(headless=not self._headed)
        login_log.step("browser_launched", ms=round((time.monotonic() - started) * 1000))
        self._context = await self._browser.new_context()
        self._page = await self._context.new_page()
        # The login site may open a short-lived popup (for example, an external
        # identity check). Record its sanitized URL and lifetime before deciding
        # whether it is safe to suppress; never close an unknown auth popup.
        self._context.on("page", self._track_secondary_page)
        await self._page.goto(url, wait_until="domcontentloaded")
        login_log.step(
            "page_goto_done",
            url=safe,
            ms=round((time.monotonic() - started) * 1000),
        )

    def _track_secondary_page(self, page: Any) -> None:
        """Log extra tabs opened by the site without exposing query strings or secrets."""
        try:
            login_log.step("secondary_page_opened", url=login_log.safe_url(getattr(page, "url", "") or ""))
            page.on(
                "domcontentloaded",
                lambda: login_log.step(
                    "secondary_page_loaded", url=login_log.safe_url(getattr(page, "url", "") or "")
                ),
            )
            page.on(
                "close",
                lambda: login_log.step(
                    "secondary_page_closed", url=login_log.safe_url(getattr(page, "url", "") or "")
                ),
            )
        except Exception:  # noqa: BLE001 - diagnostics must never affect login
            log.debug("[LOGIN] could not attach secondary-page diagnostics", exc_info=True)

    def _active_page(self) -> Any:
        """The newest still-open page; ``None`` when the window is gone."""
        pages = [p for p in (getattr(self._context, "pages", None) or []) if not p.is_closed()]
        if pages:
            return pages[-1]
        if self._page is None or self._page.is_closed():
            return None
        return self._page

    def is_closed(self) -> bool:
        """True once the user (or the site) closed every page of this window."""
        try:
            if self._browser is not None and not self._browser.is_connected():
                return True
            return self._active_page() is None
        except Exception:  # noqa: BLE001 - a dead handle counts as closed
            return True

    def page_count(self) -> int:
        """How many pages/tabs are open (popups included) — for diagnostics."""
        try:
            return len([p for p in (getattr(self._context, "pages", None) or []) if not p.is_closed()])
        except Exception:  # noqa: BLE001
            return 0

    def current_url(self) -> str:
        """Newest page's URL, stripped to scheme+host+path — never a query."""
        page = self._active_page()
        if page is None:
            return ""
        try:
            return login_log.safe_url(getattr(page, "url", "") or "")
        except Exception:  # noqa: BLE001
            return ""

    async def content(self) -> str:
        """Main document plus every child frame's document.

        Several sites (login forms among them) render inside an iframe: the
        main frame alone would show only the header and never the password
        field. Detached or unreadable frames are skipped, never fatal.
        """
        page = self._active_page()
        if page is None:
            raise RuntimeError("the login window is closed")
        main = await page.content()
        frame_list = getattr(page, "frames", None)
        if not frame_list:
            return main
        parts = [main]
        main_frame = getattr(page, "main_frame", None)
        for frame in frame_list:
            if frame is main_frame:
                continue
            try:
                parts.append(await frame.content())
            except Exception:  # noqa: BLE001 - a dead/cross-origin frame is skipped
                continue
        return "\n".join(parts)

    async def storage_state(self) -> dict[str, Any]:
        if self._context is None:
            raise RuntimeError("the login window is closed")
        return await self._context.storage_state()

    async def local_storage(self, key: str) -> str | None:
        """The site's own token from this live page's ``localStorage``.

        Read through ``page.evaluate`` on the same page the user signed in
        on. The value is returned to the broker and never logged here.
        """
        page = self._active_page()
        if page is None or not key:
            return None
        try:
            value = await page.evaluate(
                "key => { try { return window.localStorage.getItem(key); } catch (err) { return null; } }",
                key,
            )
        except Exception:  # noqa: BLE001 - a navigating page retries next poll
            return None
        return str(value) if value is not None else None

    async def wait(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))

    async def close(self) -> None:
        """Close the context and the browser, stop the driver — always safe."""
        started = time.monotonic()
        had_context = self._context is not None
        had_browser = self._browser is not None
        had_driver = self._playwright is not None
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:  # noqa: BLE001 - closing must never hide the result
                log.debug("[LOGIN] context close failed", exc_info=True)
            self._context = None
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:  # noqa: BLE001
                log.debug("[LOGIN] browser close failed", exc_info=True)
            self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:  # noqa: BLE001
                log.debug("[LOGIN] playwright stop failed", exc_info=True)
            self._playwright = None
        login_log.step(
            "window_closed",
            context=had_context,
            browser=had_browser,
            driver=had_driver,
            ms=round((time.monotonic() - started) * 1000),
        )


async def _playwright_page(url: str, headed: bool) -> PlaywrightLoginPage:
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise RuntimeError(
            "برای ورود مرورگری، Playwright نصب نیست: pip install 'bidpilot[browser]' "
            "و سپس python -m playwright install chromium"
        ) from exc
    playwright = await async_playwright().start()
    page = PlaywrightLoginPage(playwright.chromium, base_url=url, headed=headed, playwright=playwright)
    try:
        await page.goto(url)
    except BaseException as exc:
        # Never leave an orphan window behind when the login page won't open.
        login_log.lifecycle(
            "page_open_failed",
            logging.ERROR,
            url=login_log.safe_url(url),
            error=login_log.safe_error(exc),
        )
        await page.close()
        raise
    login_log.lifecycle("page_opened", url=login_log.safe_url(url), headed=headed)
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
    #: set by ``open_and_wait``: signed_in | timeout | window_closed
    reason: str = WAIT_TIMEOUT
    #: Real seconds waited in open_and_wait (success, timeout, or close).
    waited_seconds: float = 0.0
    #: Session-cookie baseline captured on the first poll (cookie mode).
    _cookie_baseline: Any = field(default=_COOKIE_UNSET, repr=False)
    #: Last poll's cookie-change observation (cookie mode; None = n/a).
    cookie_changed: bool | None = None

    @property
    def site(self) -> str:
        return str(self.profile.name or "").strip().lower()

    @property
    def auth_mode(self) -> str:
        return str(self.profile.auth.mode or "cookie").strip().lower()

    def login_target(self) -> str:
        return _absolute(self.base_url, self.login_url)

    def _session_cookie_value(self, state: Any) -> str | None:
        """The configured session cookie's value — compared in memory only.

        The value never leaves this method: only equality against the
        first-poll baseline is used, so no secret can reach a log or a message.
        """
        try:
            auth = self.settings.get("auth") if isinstance(self.settings, dict) else None
            name = str((auth or {}).get("cookie_name") or "").strip()
            if not name or not isinstance(state, dict):
                return None
            host = urlsplit(self.base_url).hostname or ""
            for cookie in state.get("cookies") or []:
                if str(cookie.get("name") or "") != name:
                    continue
                domain = str(cookie.get("domain") or "")
                if host and host not in domain:
                    continue
                return str(cookie.get("value") or "")
        except Exception:  # noqa: BLE001 - evidence must never crash the poll
            return None
        return None

    def evaluate(
        self,
        html: str,
        state: dict[str, Any],
        token: str | None = None,
        api_token: str | None = None,
    ) -> tuple[bool, str, str]:
        """The site's own evidence as ``(signed_in, state, evidence)``.

        ``evidence`` is a marker name or a short reason — never a cookie
        value and never a token.
        """
        # An API token proves API access, but some sites require a distinct
        # browser session for their web UI and proposal form.
        require_web_session = bool(
            getattr(self.profile, "require_web_session_for_api_token", False)
        )
        if api_token and not require_web_session:
            claims = decode_jwt(api_token)
            if claims is None or not claims.is_expired():
                return True, "logged_in", "api_bearer_token(request)"
        if self.auth_mode == "bearer_local_storage":
            if token:
                return True, "logged_in", "local_storage_token(page.evaluate)"
            key = self.profile.auth.local_storage_key
            if key and sessions.local_storage_value(state, key):
                return True, "logged_in", "local_storage_token(storage_state)"
            return False, "logged_out", "local_storage_token_missing"
        # Cookie mode: compare the session cookie against the first poll.
        # Bookkeeping runs BEFORE the DOM verdict so the baseline is the
        # pre-login state even when the login page itself reads logged_out.
        if self.auth_mode == "cookie":
            current = self._session_cookie_value(state)
            if self._cookie_baseline is _COOKIE_UNSET:
                self._cookie_baseline = current
                self.cookie_changed = False
            else:
                self.cookie_changed = current is not None and current != self._cookie_baseline
        try:
            verdict = self.profile.session_state(html, self.settings)
        except Exception as exc:  # noqa: BLE001 - treat a broken parser as "not yet"
            log.debug("[LOGIN] %s: session evidence failed", self.site, exc_info=True)
            return False, "unknown", f"session_state_error({type(exc).__name__})"
        state_text = str(verdict.get("state") or "unknown") or "unknown"
        evidence = str(verdict.get("evidence") or "")[:120]
        if state_text == "logged_in":
            return True, state_text, evidence
        # A landing page with no account marker (ponisha's homepage shows
        # neither «خروج» nor the guest pair) is proven by the session cookie
        # having changed since the first poll — never when the DOM explicitly
        # says logged_out (login form / guest header still on screen).
        if self.cookie_changed and state_text != "logged_out" and not require_web_session:
            auth = self.settings.get("auth") if isinstance(self.settings, dict) else None
            name = str((auth or {}).get("cookie_name") or "session")
            return True, "logged_in", f"session_cookie_changed:{name}"
        if api_token and require_web_session and state_text != "logged_out":
            return False, state_text, "api_token_without_web_session"
        return False, state_text, evidence

    def signed_in(
        self, html: str, state: dict[str, Any], token: str | None = None, api_token: str | None = None
    ) -> bool:
        """True when this page itself shows the signed-in evidence."""
        return self.evaluate(html, state, token, api_token)[0]

    def api_hosts(self) -> list[str]:
        """Hosts whose requests are watched for the Bearer token (site + its API)."""
        hosts = [urlsplit(self.base_url).hostname or ""]
        api = self.settings.get("api") if isinstance(self.settings, dict) else None
        if isinstance(api, dict):
            hosts.append(urlsplit(str(api.get("base_url") or "")).hostname or "")
        return [h for h in hosts if h]

    @staticmethod
    def _api_token(page: Any) -> str | None:
        reader = getattr(page, "captured_token", None)
        if reader is None:
            return None
        try:
            value = reader()
        except Exception:  # noqa: BLE001
            return None
        return str(value or "").strip() or None

    def _window_closed(self, page: Any) -> bool:
        checker = getattr(page, "is_closed", None)
        if checker is None:
            return False
        try:
            return bool(checker())
        except Exception:  # noqa: BLE001 - a dead handle counts as closed
            return True

    async def _live_token(self, page: Any) -> str | None:
        """The site's token from the live page itself; never logged."""
        reader = getattr(page, "local_storage", None)
        key = self.profile.auth.local_storage_key
        if reader is None or not key:
            return None
        try:
            value = await reader(key)
        except Exception:  # noqa: BLE001 - next poll tries again
            return None
        text = str(value or "").strip()
        return text or None

    async def _sleep_a_bit(self, page: Any, elapsed: float) -> None:
        remaining = self.timeout_seconds - elapsed
        if remaining <= 0:
            return
        try:
            await page.wait(min(self.poll_seconds, remaining))
        except Exception:  # noqa: BLE001 - the closed-window check decides next pass
            log.debug("[LOGIN] wait failed", exc_info=True)

    async def open_and_wait(
        self, *, page: LoginPage | None = None, clock: Callable[[], float] = time.monotonic
    ) -> LoginSession | None:
        """Poll the live page until signed in, the time is up, or the window dies.

        The window is closed in the ``finally`` on every path — success,
        timeout, a navigation that invalidates a handle, or the user closing
        the window himself. The storage state is saved only when this page
        itself showed the signed-in evidence; a timeout or a closed window
        saves nothing at all.
        """
        login_page = page
        self.reason = WAIT_TIMEOUT
        login_log.lifecycle(
            "start",
            site=self.site,
            user=sessions.user_key(self.user_id),
            url=login_log.safe_url(self.login_target()),
            auth_mode=self.auth_mode,
            headed=self.headed,
            timeout_s=self.timeout_seconds,
            poll_s=self.poll_seconds,
            page_supplied=page is not None,
        )
        try:
            if login_page is None:
                factory: PageFactory = self.page_factory or _playwright_page
                login_page = await factory(self.login_target(), self.headed)
            watcher = getattr(login_page, "watch_api", None)
            if callable(watcher):
                try:
                    watcher(self.api_hosts())
                except Exception:  # noqa: BLE001 - the DOM evidence still works
                    log.debug("[LOGIN] api watcher not attached", exc_info=True)
            started = clock()
            poll_no = 0
            last_state: str | None = None
            last_evidence: str | None = None
            last_pages: int | None = None
            while True:
                elapsed = clock() - started
                if elapsed >= self.timeout_seconds:
                    self.reason = WAIT_TIMEOUT
                    self.waited_seconds = round(elapsed, 3)
                    log.info(
                        "[LOGIN] site=%s user=%s result=timeout after=%.0fs",
                        self.site,
                        sessions.user_key(self.user_id),
                        elapsed,
                    )
                    login_log.lifecycle(
                        "timeout",
                        site=self.site,
                        user=sessions.user_key(self.user_id),
                        elapsed_s=round(elapsed, 1),
                        polls=poll_no,
                    )
                    return None
                if self._window_closed(login_page):
                    self.reason = WAIT_WINDOW_CLOSED
                    self.waited_seconds = round(elapsed, 3)
                    log.info(
                        "[LOGIN] site=%s user=%s result=window_closed after=%.0fs",
                        self.site,
                        sessions.user_key(self.user_id),
                        elapsed,
                    )
                    login_log.lifecycle(
                        "window_closed_by_user",
                        site=self.site,
                        user=sessions.user_key(self.user_id),
                        elapsed_s=round(elapsed, 1),
                        polls=poll_no,
                    )
                    return None
                poll_no += 1
                try:
                    html = await login_page.content()
                    state = await login_page.storage_state()
                    token = await self._live_token(login_page)
                    api_token = self._api_token(login_page)
                except Exception as exc:  # noqa: BLE001 - navigation/stale handle: retry
                    log.debug("[LOGIN] site=%s poll skipped", self.site, exc_info=True)
                    login_log.step(
                        "poll_error",
                        n=poll_no,
                        elapsed_s=round(elapsed, 1),
                        error=login_log.safe_error(exc),
                    )
                    await self._sleep_a_bit(login_page, clock() - started)
                    continue
                signed, state_text, evidence = self.evaluate(html, state, token, api_token)
                cookies = len(state.get("cookies") or []) if isinstance(state, dict) else 0
                origins = len(state.get("origins") or []) if isinstance(state, dict) else 0
                pages = self._page_count(login_page)
                url = self._page_url(login_page)
                fields: dict[str, Any] = {
                    "n": poll_no,
                    "elapsed_s": round(elapsed, 1),
                    "state": state_text,
                    "evidence": evidence,
                    "pages": pages,
                    "url": url,
                    "url_hit": _check_path_hit(url, self.settings),
                    "cookies": cookies,
                    "origins": origins,
                    "api_token_seen": bool(api_token),
                }
                if self.auth_mode == "bearer_local_storage":
                    fields["token_present"] = bool(token) or bool(
                        sessions.local_storage_value(state, self.profile.auth.local_storage_key)
                    )
                if self.auth_mode == "cookie":
                    # Observation only (bool/None) — the cookie value itself
                    # is never part of any log line.
                    fields["session_cookie_changed"] = self.cookie_changed
                login_log.step("poll", **fields)
                # Log every evidence *change* — even when the state itself
                # stays logged_out — so the diagnosis trail shows what the
                # page looked like over time, not only state flips.
                if state_text != last_state or evidence != last_evidence:
                    extra = {"token_present": fields["token_present"]} if "token_present" in fields else {}
                    login_log.lifecycle(
                        "evidence",
                        site=self.site,
                        state=state_text,
                        evidence=evidence,
                        elapsed_s=round(elapsed, 1),
                        polls=poll_no,
                        **extra,
                    )
                    last_state = state_text
                    last_evidence = evidence
                if pages is not None and last_pages is not None and pages != last_pages:
                    login_log.step("pages_changed", was=last_pages, now=pages, url=url)
                if pages is not None:
                    last_pages = pages
                if signed:
                    path = self._save(state)
                    self.reason = WAIT_SIGNED_IN
                    waited = round(clock() - started, 3)
                    self.waited_seconds = waited
                    login_log.lifecycle(
                        "saved",
                        site=self.site,
                        user=sessions.user_key(self.user_id),
                        path=str(path),
                        waited_s=waited,
                        cookies=cookies,
                        origins=origins,
                        auth_mode=self.auth_mode,
                        polls=poll_no,
                    )
                    return LoginSession(
                        site=self.site,
                        user_id=sessions.user_key(self.user_id),
                        auth_mode=self.auth_mode,
                        cookie_header=sessions.cookie_header(state, self.base_url),
                        token=sessions.local_storage_value(state, self.profile.auth.local_storage_key)
                        or api_token
                        or None,
                        storage_path=str(path),
                        waited_seconds=waited,
                    )
                await self._sleep_a_bit(login_page, clock() - started)
        finally:
            if login_page is not None:
                try:
                    await login_page.close()
                except Exception:  # noqa: BLE001 - closing must never hide the result
                    log.debug("[LOGIN] close failed", exc_info=True)
            login_log.step("waiter_done", reason=self.reason)

    @staticmethod
    def _page_count(page: Any) -> int | None:
        counter = getattr(page, "page_count", None)
        if counter is None:
            return None
        try:
            return int(counter())
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _page_url(page: Any) -> str:
        reader = getattr(page, "current_url", None)
        if reader is None:
            return ""
        try:
            return login_log.safe_url(reader())
        except Exception:  # noqa: BLE001
            return ""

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
    "WAIT_SIGNED_IN",
    "WAIT_TIMEOUT",
    "WAIT_WINDOW_CLOSED",
    "LoginBroker",
    "LoginPage",
    "LoginSession",
    "PlaywrightLoginPage",
]
