"""Config-driven HTML marketplace adapter — the base every site shares.

A marketplace is described by ``<package>/config.yaml``:

* ``base_url`` and the listing path/pagination,
* ``card_selectors`` + ``fields`` (title, link, budget, skills, …),
* ``detail`` selectors for the full description,
* ``bid`` form selectors, success/failure markers,
* ``auth`` (cookie / credentials / none).

The code below never mentions a specific site: adding a marketplace is a YAML
file plus a three-line subclass, and switching between them happens in Telegram
(``/site``). Credentials come from :mod:`bidpilot.credentials`, so every site has
its own account stored under ``credentials.<site>.*``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import re
import time
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx
import yaml
from bs4 import BeautifulSoup

from ..config import AppConfig, Secrets
from ..credentials import SiteCredentials, site_credentials
from ..jwt_token import TokenClaims, decode_jwt, token_is_expired
from ..llm_providers import build_client, resolve_chain
from ..models import Project, Proposal, SubmissionResult, SubmissionStatus
from ..proposals.plan import ProposalPlan, ProposalSettings
from ..proposals.plan import build_plan as build_proposal_plan
from ..proposals.plan import should_skip as proposal_should_skip
from . import html_parser as parser
from .base import AuthenticationRequiredError, JavaScriptRequiredError, Source, SourceError
from .browser_submit import submit_js_managed_form
from .discovery import (
    MAX_DETAIL_PAGES,
    MAX_PROJECTS,
    MAX_STEPS,
    DiscoveryAgent,
    DiscoveryError,
    DiscoveryResult,
)
from .site_api import SiteProfile
from .trigger_submit import submit_proposal_modal

log = logging.getLogger(__name__)


def _diagnostics_on() -> bool:
    """Screenshots/HTML of failed submissions are written only while admin logging is on."""
    try:
        from ..logging_utils import is_logging_enabled

        return is_logging_enabled()
    except Exception:  # pragma: no cover
        return False


def load_yaml_settings(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _trigger_label(profile: SiteProfile, html: str) -> str:
    """The visible trigger label, when the site profile can read one."""
    reader = getattr(profile, "proposal_trigger_label", None)
    return str(reader(html) or "") if callable(reader) else ""


def _javascript_required_message(site_notice: str = "") -> str:
    detail = (
        f"پیام سایت: {site_notice[:180]}" if site_notice else "سایت اجرای JavaScript در مرورگر را لازم دانست."
    )
    return (
        f"{detail} BidPilot در این اتصال HTTP مستقیم کار می‌کند و JavaScript "
        "اجرا نمی‌کند؛ این منبع موقتاً متوقف می‌شود و پس از مکث خودکار دوباره تلاش می‌کند. "
        "ثبت پیشنهاد تأیید نشده است."
    )


def _retry_delay(attempt: int, *, retry_after: str | None = None) -> float:
    """Exponential backoff with jitter for idempotent GET retries.

    The old fixed ``0.5 * attempt`` (<=1.5s) schedule retried a throttling
    server almost immediately, which is exactly how a polite client becomes
    a banned one (the ``RemoteProtocolError`` disconnects in production logs).
    A server-provided ``Retry-After`` always wins.
    """
    if retry_after:
        try:
            return min(60.0, max(1.0, float(retry_after)))
        except (TypeError, ValueError):
            pass  # HTTP-date form: rare here; fall through to backoff
    return min(16.0, (2.0 ** max(0, attempt - 1)) + random.uniform(0.0, 0.5))


_OWN_BIDS_CACHE_SECONDS = 300.0
_USER_ID_CACHE_SECONDS = 1800.0


class ListSourceConfigError(SourceError):
    """The list URL or the account id is missing/broken; the user must fix it.

    A distinct type because the ``selectors_first`` retry must not turn this
    into an AI-discovery attempt or an empty run.
    """


_BAD_LIST_URL = (
    "نشانی صفحه‌ی پروژه‌ها معتبر نیست: {value!r}. "
    "در config.yaml همین منبع، مقدار «list.search_url» را با یک نشانی کامل "
    "(مثل https://example.com/search/projects?q=123) پر کن."
)


def list_request_target(list_cfg: dict[str, Any], base_url: str) -> tuple[str, str]:
    """Where the project list comes from: ``(request target, absolute url)``.

    ``list.search_url`` wins when it is set: a site can then serve a search page
    it already filtered itself (for example by the logged-in profile's skills),
    instead of the whole open-project list. ``list.path`` stays the fallback for
    every source that does not set a search URL, so their behaviour is unchanged.
    """
    raw = list_cfg.get("search_url")
    if raw is None:
        raw = list_cfg.get("path") or "/"
    if not isinstance(raw, str) or not raw.strip():
        raise SourceError(_BAD_LIST_URL.format(value=raw))
    target = raw.strip()
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc:
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc or not parsed.path:
            raise SourceError(_BAD_LIST_URL.format(value=raw))
        return target, target
    if not target.startswith("/") or target.startswith("//"):
        raise SourceError(_BAD_LIST_URL.format(value=raw))
    return target, urljoin(base_url + "/", target.lstrip("/"))


def with_page_param(target: str, page_param: str, page: int) -> str:
    """Add ``page`` to a list URL without losing its own query.

    A profile-filter parameter lives in the search URL itself; passing ``page`` as
    an httpx ``params`` argument replaces that query instead of extending it, so
    page 2 would silently read the site-wide list.
    """
    parsed = urlsplit(target)
    query = [
        (key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True) if key != page_param
    ]
    query.append((page_param, str(page)))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


_NO_USER_ID = (
    "شناسه‌ی کاربری این سایت در دسترس نیست: در config.yaml مقدار «list.search_url» خالی است "
    "و شناسه هم از نشست ذخیره‌شده خوانده نشد. یک‌بار در «/market» با حساب پونیشا وارد شو، "
    "یا نشانی جست‌وجوی خودت را (که شناسه‌ات در آن هست) در list.search_url بگذار."
)
_TOKEN_EXPIRED = (
    "توکن ورود این سایت منقضی شده است و دیگر نمی‌توان با آن به حساب وصل شد. "
    "یک‌بار در «/market» دوباره وارد حساب شو تا توکن و نشست تازه ذخیره شود."
)
_NO_USER_ID_IN_CONFIGURED_URL = (
    "نشانی «list.search_url» در config.yaml شناسه‌ی کاربری ندارد و شناسه هم از "
    "نشست ذخیره‌شده خوانده نشد. یا پارامتر {param}=<شناسه‌ی خودت> را به همان نشانی اضافه کن، "
    "یا یک‌بار در «/market» با حساب همین سایت وارد شو."
)


class SearchTarget(NamedTuple):
    """The list URL plus where its account id came from."""

    target: str
    url: str
    user_id: int | None
    user_id_source: str  # "config" | "session" | ""


class ListingCheck(NamedTuple):
    """Whether the project list itself can be read, and how that was decided.

    Judged only from the source's own list URL — never from the account page:
    a Next.js dashboard shell is expected to contain no project cards.
    Ponisha also reports explicit web-login markers from that same listing.
    """

    ok: bool
    detail: str
    projects: int = 0
    url: str = ""
    status: int = 0
    user_id: int | None = None
    user_id_source: str = ""
    reason_code: str = ""
    web_session_state: str = ""
    web_session_evidence: str = ""


def search_url_user_id(url: str, param: str) -> int | None:
    """The account id already written in a configured search URL, if any."""
    for key, value in parse_qsl(urlsplit(url).query, keep_blank_values=True):
        if key == param and str(value).strip().isdigit():
            number = int(str(value).strip())
            return number if number > 0 else None
    return None


def with_user_id_param(url: str, user_id: int, param: str) -> str:
    """Same URL, with ``param=<user_id>`` set and any other value replaced."""
    parsed = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True) if key != param]
    query.append((param, str(user_id)))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def merge_settings(defaults: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    merged = dict(defaults)
    for key, value in (overrides or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged


class _PlaybookLLMChain:
    """Try the configured provider chain instead of pinning playbook learning to index zero."""

    def __init__(self, clients: list[tuple[str, Any]]) -> None:
        self.clients = clients

    async def complete(self, *args: Any, **kwargs: Any) -> Any:
        last_error: Exception | None = None
        for provider_id, client in self.clients:
            try:
                return await client.complete(*args, **kwargs)
            except Exception as exc:  # provider limits/outages may permit the next configured key
                last_error = exc
                log.warning(
                    "[PLAYBOOK][LLM-FALLBACK] provider=%s error_type=%s",
                    provider_id,
                    type(exc).__name__,
                )
        if last_error is not None:
            raise last_error
        raise RuntimeError("no playbook LLM provider is configured")


def _record_verify(source: Any, ok: bool, reason_code: str, **fields: object) -> None:
    """Log and remember exactly why a session check passed or failed (no secrets).

    A module-level function on purpose: diagnostics must work for any source-like
    object and can never change the verification result.
    """
    report: dict[str, object] = {"ok": ok, "reason_code": reason_code, **fields}
    try:
        source.last_verify_report = report
    except Exception:  # noqa: BLE001
        pass
    try:
        import logging as _logging

        from .. import obs

        obs.event(
            "site_session_verify",
            _logging.INFO if ok else _logging.WARNING,
            site=getattr(source, "name", ""),
            **report,
        )
    except Exception:  # noqa: BLE001 - diagnostics must never change the result
        log.debug("session verify event not recorded")


def _cookie_names(client: Any) -> list[str]:
    """Names (never values) of the cookies a client will send."""
    try:
        return sorted({str(cookie.name) for cookie in client.cookies.jar})[:30]
    except Exception:  # noqa: BLE001
        return []


class HtmlMarketSource(Source):
    """Fetch projects and post bids on any HTML marketplace."""

    #: file with the site's selectors; subclasses point at their package config
    config_file: Path = Path("config.yaml")
    #: settings fallback when nothing else is configured
    default_base_url: str = ""
    #: every site-specific answer comes from here; a new site overrides it
    site_profile: SiteProfile = SiteProfile()

    def __init__(
        self,
        settings: dict[str, Any],
        config: AppConfig,
        secrets: Secrets,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        defaults = getattr(type(self), "default_settings", None)
        if not isinstance(defaults, dict):
            defaults = load_yaml_settings(self.config_file)
        merged = merge_settings(defaults, settings or {})
        if getattr(type(self), "_bidpilot_custom_marketplace", False):
            # User/source overrides must not be able to unlock or rewrite the
            # administrator-controlled custom-marketplace submission path.
            trusted_bid = dict(defaults.get("bid") or {})
            effective_bid = dict(merged.get("bid") or {})
            for key in (
                "enabled",
                "disabled_reason",
                "browser_submit",
                "form_selectors",
                "fields",
                "success_text_contains",
            ):
                if key in trusted_bid:
                    effective_bid[key] = trusted_bid[key]
                else:
                    effective_bid.pop(key, None)
            merged["bid"] = effective_bid
        if not merged.get("base_url") and self.default_base_url:
            merged["base_url"] = self.default_base_url
        super().__init__(merged, config, secrets, client)
        #: what the AI discovery did on the last run (shown by /preview and the digest)
        self.last_discovery: DiscoveryResult | None = None
        self.last_discovery_error: str = ""
        self._llm_clients: list[Any] = []
        #: the last AI discovery, reused for a while so a 2-minute poll loop
        #: cannot burn a free tier with the same pages over and over
        self._last_projects: list[Project] = []
        self._last_fetch_at: float = 0.0
        #: no AI attempts until then (a blocked provider must not be hammered
        #: every poll interval: Groq's 403 for Iranian IPs is not transient)
        self._discovery_blocked_until: float = 0.0
        #: Cache successful detail HTML across poll cycles to avoid hammering
        #: the same 25 detail pages every two minutes.
        self._detail_html_cache: dict[str, tuple[float, str]] = {}
        #: the logged-in account's own site id (never a secret) and when it was read
        self._user_id_cache: int | None = None
        self._user_id_at: float = 0.0
        #: status/final URL of the last get_html() response (diagnostics only)
        self._last_get_status = 0
        self._last_get_final_url = ""
        #: project ids this account already bid on (from the site's API)
        self._own_bids_cache: set[str] = set()
        self._own_bids_at: float = 0.0
        #: confirmed proposals sent by this process (per-run limit)
        self._sent_this_run = 0
        #: set only when verify_session() saw the site's own logged-in markers
        self._session_proven = False
        #: set by check_site() only right after the browser itself proved the login
        self.allow_differential_proof = False
        #: machine-readable result of the last verify_session() (never holds values)
        self.last_verify_report: dict[str, object] = {}
        legacy = secrets.model_dump() if hasattr(secrets, "model_dump") else {}
        try:
            from ..per_user import current_chat_id

            chat_id = current_chat_id.get()
        except Exception:  # noqa: BLE001 - CLI and isolated adapter use
            chat_id = None
        # Keep the owner scope on the source instance: close() may happen after
        # the contextvar used to construct this object has been reset.
        self._credential_chat_id = str(chat_id) if chat_id is not None else None
        # A one-time route candidate may only be replayed by the account that
        # learned it. Store an irreversible scoped tag, never the Telegram ID.
        self._playbook_owner_id = (
            hashlib.sha256(str(chat_id).encode("utf-8")).hexdigest()[:24] if chat_id is not None else "cli"
        )
        self.credentials: SiteCredentials = site_credentials(
            self.name,
            legacy=legacy,
            method_default=str((self.settings.get("auth") or {}).get("mode") or "cookie"),
        )

    # ------------------------------------------------------------- settings
    def _stamp_rules(self, projects: list[Project]) -> list[Project]:
        """Give every project the text rules of its site, for the generator.

        The proposal generator is shared by all sites, so it reads the rules as
        plain data from the project instead of importing a site module.
        """
        rules = self.site_profile.proposal_rules()
        if not rules:
            return projects
        for project in projects:
            raw = dict(project.raw or {})
            raw["proposal_rules"] = rules
            project.raw = raw
        return projects

    def site_config(self) -> dict[str, Any]:
        return self.settings

    # ------------------------------------------------------------ auth/http
    def cookies(self) -> dict[str, str] | httpx.Cookies:
        """This user's browser-scoped cookies, with legacy flat-cookie fallback."""
        state = self.browser_storage_state()
        if state is None:
            cookies = super().cookies()
            cookies.update(self.credentials.cookies)
            return cookies

        from ..sessions import httpx_cookies

        scoped = httpx_cookies(state, self.base_url)
        scoped_names = {cookie.name for cookie in scoped.jar}
        host = urlsplit(self.base_url).hostname or ""
        for name, value in super().cookies().items():
            if name not in scoped_names:
                scoped.set(name, value, domain=host, path="/")
        return scoped

    def headers(self) -> dict[str, str]:
        headers = super().headers()
        headers.update(self.credentials.headers or {})
        # Some site tokens authenticate only their API; this shared header set
        # is also used for HTML pages. Preserve other adapters' auth modes.
        if not getattr(self.site_profile, "api_token_only", False):
            token = self.bearer_token()
            if token:
                spec = self.site_profile.auth
                header = str(spec.token_header or "Authorization")
                prefix = str(spec.token_prefix or "").strip()
                headers[header] = f"{prefix} {token}".strip() if prefix else token
        return headers

    def auth_mode(self) -> str:
        """The auth strategy in use: settings first, then the site profile."""
        configured = str((self.settings.get("auth") or {}).get("mode") or "").strip()
        profile = getattr(self, "site_profile", None)
        profile_mode = getattr(getattr(profile, "auth", None), "mode", "") if profile is not None else ""
        return configured or str(profile_mode or "cookie")

    # -------------------------------------------------------- token / api
    def api_settings(self) -> dict[str, Any]:
        cfg = self.settings.get("api")
        return dict(cfg) if isinstance(cfg, dict) else {}

    def bearer_token(self) -> str:
        """The stored Bearer token, or "" when missing/expired."""
        credentials = getattr(self, "credentials", None)
        token = str(getattr(credentials, "token", None) or "").strip()
        if not token:
            return ""
        if token_is_expired(getattr(credentials, "token_expires_at", None)):
            return ""
        return token

    def token_claims(self) -> TokenClaims | None:
        """Claims of the stored token (``None`` when there is no usable token)."""
        token = self.bearer_token()
        return decode_jwt(token) if token else None

    def api_url(self, path: str) -> str:
        base = str(self.api_settings().get("base_url") or "").strip().rstrip("/")
        if not base:
            return ""
        if not path:
            return base
        return urljoin(base + "/", path.lstrip("/"))

    async def api_get_json(self, path: str) -> Any | None:
        """GET a JSON endpoint with the Bearer token (never the login cookie alone)."""
        url = self.api_url(path)
        token = self.bearer_token()
        if not url or not token:
            return None
        try:
            client = await self.client()
            spec = self.site_profile.auth
            header = str(spec.token_header or "Authorization")
            prefix = str(spec.token_prefix or "").strip()
            auth_value = f"{prefix} {token}".strip() if prefix else token
            response = await client.get(
                url,
                headers={"accept": "application/json", header: auth_value},
            )
        except httpx.HTTPError as exc:
            log.warning(
                "[API][GET] source=%s path=%s outcome=network_error error_type=%s",
                self.name,
                path,
                type(exc).__name__,
            )
            return None
        log.info("[API][GET] source=%s path=%s status=%s", self.name, path, response.status_code)
        if response.status_code != 200:
            return None
        try:
            return response.json()
        except ValueError:
            return None

    @staticmethod
    def _safe_diagnostic_url(url: str) -> str:
        """Strip query strings/fragments so diagnostic logs cannot expose tokens."""
        parsed = urlsplit(str(url))
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))

    async def get_html(self, path: str, **kwargs: Any) -> str:
        """Fetch HTML with bounded retries for transient, idempotent GET failures."""
        diagnostics = bool(
            (self.settings.get("discovery") or {}).get("log_extraction_details")
            or (self.settings.get("discovery") or {}).get("log_http_details")
        )
        requested = str(path)
        if not urlsplit(requested).scheme:
            requested = urljoin(self.base_url + "/", requested.lstrip("/"))
        safe_requested = self._safe_diagnostic_url(requested)
        params = kwargs.get("params")
        param_keys = sorted(str(key) for key in params.keys()) if hasattr(params, "keys") else []
        if diagnostics:
            log.info(
                "[HTTP][REQUEST] source=%s url=%s params_keys=%r",
                self.name,
                safe_requested,
                param_keys,
            )

        client = await self.client()
        http_cfg = self.settings.get("http") or {}
        attempts = max(1, min(4, int(http_cfg.get("get_attempts", 3))))
        response: httpx.Response | None = None
        for attempt in range(1, attempts + 1):
            try:
                response = await client.get(path, **kwargs)
            except httpx.HTTPError as exc:
                if attempt < attempts:
                    delay = _retry_delay(attempt)
                    log.warning(
                        "[HTTP][RETRY] source=%s url=%s attempt=%s/%s error_type=%s retry_in=%.1fs",
                        self.name,
                        safe_requested,
                        attempt,
                        attempts,
                        type(exc).__name__,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                log.error(
                    "[HTTP][FAILED] source=%s url=%s attempts=%s error_type=%s",
                    self.name,
                    safe_requested,
                    attempts,
                    type(exc).__name__,
                )
                raise SourceError(
                    f"GET {safe_requested} failed after {attempts} attempts: {type(exc).__name__}"
                ) from exc

            if response.status_code == 429 or response.status_code >= 500:
                if attempt < attempts:
                    delay = _retry_delay(attempt, retry_after=response.headers.get("retry-after"))
                    log.warning(
                        "[HTTP][RETRY] source=%s url=%s attempt=%s/%s status=%s retry_in=%.1fs",
                        self.name,
                        safe_requested,
                        attempt,
                        attempts,
                        response.status_code,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
            break

        assert response is not None
        self._last_get_status = int(response.status_code)
        self._last_get_final_url = self._safe_diagnostic_url(str(response.url))
        if diagnostics:
            redirects = [
                (item.status_code, self._safe_diagnostic_url(str(item.url))) for item in response.history
            ]
            log.info(
                "[HTTP][RESPONSE] source=%s status=%s requested=%s final_url=%s "
                "content_type=%r html_chars=%s redirects=%r",
                self.name,
                response.status_code,
                safe_requested,
                self._safe_diagnostic_url(str(response.url)),
                response.headers.get("content-type", ""),
                len(response.text or ""),
                redirects,
            )

        if response.status_code >= 400:
            log.warning(
                "[HTTP][FAILED] source=%s requested=%s status=%s",
                self.name,
                safe_requested,
                response.status_code,
            )
            raise SourceError(f"GET {safe_requested} -> HTTP {response.status_code}")
        return response.text

    def _login_route_gate(self) -> tuple[bool, str]:
        """The shared route must be approved before a per-user credential is tested."""
        auth = self.settings.get("auth") or {}
        if auth.get("mode") == "none":
            return True, ""
        try:
            from ..user_sites import site_login_path_ready

            if not site_login_path_ready(self.name):
                return False, (
                    f"مسیر ورود «{self.name}» فعلاً تأییدشده یا فعال نیست؛ "
                    "این سایت تا پایان تحلیل و آزمون مجدد متوقف می‌ماند."
                )
        except Exception:  # noqa: BLE001 - inability to verify the route must fail closed
            return False, f"وضعیت مسیر ورود «{self.name}» قابل تأیید نیست؛ عملیات ورود متوقف شد."
        return True, ""

    def _verified_login_gate(self) -> tuple[bool, str]:
        """Live reads/bids require both a site-proven route and this user's tested session."""
        auth = self.settings.get("auth") or {}
        if auth.get("mode") == "none":
            return True, ""
        credentials = getattr(self, "credentials", None)
        if credentials is None or not credentials.verified_ready:
            return False, (
                f"نشست شخصی شما برای «{self.name}» هنوز توسط خود سایت تأیید نشده است؛ "
                "از /market همین سایت را متصل و آزمایش کن."
            )
        if getattr(
            getattr(self, "site_profile", None), "require_web_session_for_api_token", False
        ) and not getattr(self, "_session_proven", False):
            return False, (
                f"نشست وب «{self.name}» در این اجرا تأیید نشده است؛ "
                "برای جلوگیری از ارسال اشتباه، پیشنهاد ثبت نمی‌شود. /market را بررسی کن."
            )
        return self._login_route_gate()

    def credentials_present(self) -> bool:
        auth = self.settings.get("auth") or {}
        mode = self.auth_mode()
        if mode == "none":
            return True
        if mode == "bearer_local_storage":
            return bool(self.bearer_token())
        if self.credentials.ready:
            return True
        if mode == "cookie":
            return bool(self.credentials.cookies) or bool(auth.get("allow_anonymous"))
        return False

    async def login(self) -> bool:
        """Nothing to post: the session is the cookie (or token) the user saved.

        There is no username/password login in this code base. The user signs in
        in a real browser (:mod:`bidpilot.login_broker`) and only the resulting
        session reaches the client.
        """
        auth = self.settings.get("auth") or {}
        return bool(self.credentials.cookies) or bool(auth.get("allow_anonymous"))

    async def _anonymous_rejected(self, path: str) -> tuple[bool, dict[str, object]]:
        """Would the same page turn a visitor *without* our cookie away (login redirect / 401 / 403)?"""
        try:
            # Public headers only: self.headers() also carries the user's credential
            # headers, which would defeat the comparison and leak the session.
            public_headers = {
                "User-Agent": self.config.runtime.user_agent,
                "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.5",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
            async with httpx.AsyncClient(
                base_url=self.base_url,
                headers=public_headers,
                timeout=self.config.runtime.request_timeout_seconds,
                follow_redirects=True,
            ) as anonymous:
                response = await anonymous.get(path)
        except Exception as exc:  # noqa: BLE001
            return False, {
                "anonymous_probe_error": type(exc).__name__,
                "anonymous_probe_timeout": isinstance(exc, (httpx.TimeoutException, TimeoutError)),
            }
        final_path = urlsplit(str(response.url)).path.casefold()
        rejected = response.status_code in (401, 403) or bool(
            re.search(r"/(?:login|signin|sign-in)(?:/|$)", final_path)
        )
        return rejected, {
            "anonymous_status": response.status_code,
            "anonymous_final_path": final_path,
        }

    def _invalidate_expired_session(self) -> None:
        """Invalidate this account's verification after explicit session rejection."""
        self._session_proven = False
        chat_id = getattr(self, "_credential_chat_id", None)
        try:
            from ..credentials import invalidate_credentials_verification, site_credentials
            from ..settings_store import get_store

            store = get_store()
            invalidate_credentials_verification(store, self.name, chat_id=chat_id)
            self.credentials = site_credentials(
                self.name,
                store,
                chat_id=chat_id,
                method_default=str((self.settings.get("auth") or {}).get("mode") or "cookie"),
            )
        except Exception as exc:  # noqa: BLE001 - never mask the authentication result
            log.debug("%s: could not invalidate expired session mark (%s)", self.name, type(exc).__name__)

    def browser_storage_state(self) -> dict[str, Any] | None:
        """This user's full saved browser state, when it matches the stored credentials.

        Written by the browser login. It is used only while its cookie header still
        equals the credentials in the store, so a session pasted or refreshed some
        other way is never shadowed by an older file.
        """
        try:
            from .. import sessions

            chat_id = getattr(self, "_credential_chat_id", None)
            state = sessions.read_storage_state(self.name, chat_id or sessions.DEFAULT_USER_ID)
            if not state:
                return None
            saved = str(getattr(self.credentials, "cookie", "") or "").strip()
            if saved and sessions.cookie_header(state, self.base_url).strip() != saved:
                return None
            return state
        except Exception:  # noqa: BLE001 - fall back to the cookie jar
            log.debug("[BID] storage state unavailable", exc_info=True)
            return None

    def browser_api_auth(self) -> dict[str, str] | None:
        """Return this user's valid Bearer token scoped to the site's API origin."""
        token = self.bearer_token()
        api_base_url = str(self.api_settings().get("base_url") or "").strip()
        if not token or not api_base_url:
            return None
        spec = self.site_profile.auth
        return {
            "api_base_url": api_base_url,
            "token": token,
            "header": str(spec.token_header or "Authorization"),
            "prefix": str(spec.token_prefix or "").strip(),
        }

    async def verify_session(self) -> tuple[bool, str]:
        """Verify available credentials without conflating API and web login.

        Cookie mode cannot be *proved* without a request, so we fetch
        ``auth.check_path`` and look for the site's own markers. API tokens are
        verified against their API but do not by themselves prove web login.
        When a page is inconclusive we say so instead of blocking the user.
        """
        self._session_proven = False
        auth = self.settings.get("auth") or {}
        # Some callers pass a light stand-in object; it has no helper method.
        mode = self.auth_mode() if hasattr(self, "auth_mode") else str(auth.get("mode") or "cookie")
        if mode == "none":
            _record_verify(self, True, "auth_not_required")
            return True, "این سایت ورود لازم ندارد."
        if mode == "bearer_local_storage":
            # This site keeps its login in localStorage, not in a cookie. The
            # token is the whole session: no token means the user is logged out,
            # and a stored token is sent with every request.
            key = str(getattr(self.site_profile.auth, "local_storage_key", "") or "")
            stored = str(getattr(self.credentials, "token", None) or "").strip()
            if not stored:
                _record_verify(self, False, "logged_out", local_storage_key=key)
                return (
                    False,
                    f"توکن ورود «{self.name}» ذخیره نشده است (کلید {key or 'auth-token'} در "
                    "localStorage خالی است)؛ یک‌بار در «/market» با مرورگر وارد شو.",
                )
            if not self.bearer_token():
                self._invalidate_expired_session()
                _record_verify(self, False, "token_expired", local_storage_key=key)
                return False, _TOKEN_EXPIRED
            self._session_proven = True
            _record_verify(self, True, "bearer_token_present", local_storage_key=key)
            return True, "توکن ورود همین سایت ذخیره شده است ✅"
        if not self.credentials.ready:
            _record_verify(self, False, "no_stored_session")
            return False, f"نشست «{self.name}» ثبت نشده است — /market را برای همین سایت بزن."
        # This is the operation that proves a new user's credentials. It must
        # require the shared site route, but cannot require verified_ready yet:
        # that flag is written only after this check returns success.
        route_ok, route_message = self._login_route_gate()
        if not route_ok:
            _record_verify(self, False, "login_route_gate_blocked", gate_message=route_message[:200])
            return False, route_message

        # A captured Bearer token proves API access, not necessarily the
        # server-rendered marketplace session used by proposal forms.
        stored_token = str(getattr(self.credentials, "token", None) or "").strip()
        api_cfg = self.api_settings() if callable(getattr(self, "api_settings", None)) else {}
        me_path = str(api_cfg.get("me_path") or "").strip()
        if stored_token and me_path:
            if not self.bearer_token():
                self._invalidate_expired_session()
                _record_verify(self, False, "token_expired")
                return False, _TOKEN_EXPIRED
            payload = await self.api_get_json(me_path)
            user_id = parser.user_id_from_json(payload) if payload is not None else None
            if payload is not None and user_id is not None:
                require_web_session = bool(
                    getattr(
                        getattr(self, "site_profile", None),
                        "require_web_session_for_api_token",
                        False,
                    )
                )
                if require_web_session:
                    listing = await self.check_listing()
                    web_state = str(getattr(listing, "web_session_state", "") or "")
                    web_evidence = str(getattr(listing, "web_session_evidence", "") or "")
                    if web_state == "logged_in":
                        self._session_proven = True
                        _record_verify(
                            self,
                            True,
                            "web_session_logged_in",
                            api_session_ok=True,
                            user_id=user_id,
                            web_session_state=web_state,
                            web_session_evidence=web_evidence,
                            listing_reason_code=str(getattr(listing, "reason_code", "") or ""),
                        )
                        return True, "نشست وب حساب کاربری تأیید شد ✅"

                    self._invalidate_expired_session()
                    reason_code = "web_session_guest" if web_state == "logged_out" else "web_session_unproven"
                    _record_verify(
                        self,
                        False,
                        reason_code,
                        api_session_ok=True,
                        user_id=user_id,
                        web_session_state=web_state or "unknown",
                        web_session_evidence=web_evidence,
                        listing_reason_code=str(getattr(listing, "reason_code", "") or ""),
                    )
                    return False, (
                        "ورود به وب‌سایت پونیشا تأیید نشد؛ برای جلوگیری از ارسال پیشنهاد، "
                        "نشست را از /market دوباره بررسی کن."
                    )
                _record_verify(self, True, "token_accepted_by_api", user_id=user_id)
                return (
                    True,
                    "توکن API حساب معتبر است؛ ورود در وب‌سایت و امکان ثبت پیشنهاد جداگانه بررسی می‌شود.",
                )
            self._invalidate_expired_session()
            _record_verify(self, False, "token_rejected_by_api")
            return (
                False,
                f"سایت «{self.name}» این توکن را نپذیرفت؛ یک‌بار در «/market» دوباره وارد حساب شو تا توکن تازه ذخیره شود.",
            )

        if auth.get("mode") == "credentials":
            ok, detail = await self.login()
            if not ok:
                _record_verify(self, False, "credentials_login_failed")
                return False, detail or "لاگین با نام کاربری/رمز ناموفق بود (کپچا یا رمز اشتباه)."

        html = ""
        errors: list[str] = []
        candidates = [auth.get("check_path") or "/"]
        if candidates[0] != "/":
            candidates.append("/")  # a guessed dashboard path must not be fatal
        client = await self.client()
        sent_cookie_names = _cookie_names(client)
        attempts: list[str] = []
        last_status = 0
        last_final_path = ""
        checked_path = candidates[0]
        for path in dict.fromkeys(candidates):
            try:
                response = await client.get(path)
            except Exception as exc:
                errors.append(f"{path}: {type(exc).__name__}")
                attempts.append(f"{path} -> {type(exc).__name__}")
                continue

            final_path = urlsplit(str(response.url)).path.casefold()
            last_status, last_final_path, checked_path = response.status_code, final_path, str(path)
            attempts.append(f"{path} -> {response.status_code} {final_path}")
            log.debug(
                "[AUTH][VERIFY-RESPONSE] source=%s requested_path=%s status=%s final_path=%s html_chars=%s",
                self.name,
                urlsplit(str(path)).path,
                response.status_code,
                final_path,
                len(response.text or ""),
            )
            if response.status_code in (401, 403) or re.search(
                r"/(?:login|signin|sign-in)(?:/|$)", final_path
            ):
                self._invalidate_expired_session()
                _record_verify(
                    self,
                    False,
                    "redirected_to_login_or_denied",
                    check_path=str(path),
                    status=response.status_code,
                    final_path=final_path,
                    redirect_hops=len(response.history),
                    cookie_names_sent=sent_cookie_names,
                )
                return (
                    False,
                    f"سایت «{self.name}» به صفحهٔ ورود هدایت کرد یا دسترسی را رد کرد؛ "
                    "نشست همین سایت را از /market دوباره متصل کن.",
                )
            if response.status_code >= 400:
                errors.append(f"{path}: HTTP {response.status_code}")
                continue
            html = response.text
            break
        if not html:
            _record_verify(
                self,
                False,
                "check_page_unreachable",
                attempts=attempts[:3],
                cookie_names_sent=sent_cookie_names,
            )
            return False, "صفحه‌ی بررسی باز نشد: " + "؛ ".join(errors[:2])

        marker_soup = BeautifulSoup(html or "", "lxml")
        for element in marker_soup(["script", "style", "noscript", "template"]):
            element.decompose()
        hidden_selectors = (
            "[hidden]",
            '[aria-hidden="true"]',
            '[style*="display:none"]',
            '[style*="display: none"]',
            '[style*="visibility:hidden"]',
            '[style*="visibility: hidden"]',
        )
        for element in marker_soup.select(", ".join(hidden_selectors)):
            element.decompose()
        lowered = " ".join(marker_soup.get_text(" ", strip=True).casefold().split())
        logged_in = [str(m).casefold() for m in (auth.get("logged_in_markers") or []) if m]
        login_only = [str(m).casefold() for m in (auth.get("login_markers") or []) if m]
        has_logged_in_marker = bool(logged_in and any(marker in lowered for marker in logged_in))
        has_login_marker = bool(login_only and any(marker in lowered for marker in login_only))

        # A login-page marker takes precedence when a response contains both
        # (for example, a public page with cached or hidden account-menu markup).
        evidence: dict[str, object] = {
            "check_path": checked_path,
            "status": last_status,
            "final_path": last_final_path,
            "html_chars": len(html),
            "visible_text_chars": len(lowered),
            "logged_in_markers_configured": len(logged_in),
            "login_markers_configured": len(login_only),
            "next_js_shell": "__next_data__" in html.casefold() or 'id="__next"' in html.casefold(),
            "cookie_names_sent": sent_cookie_names,
        }
        if has_login_marker:
            self._invalidate_expired_session()
            _record_verify(self, False, "login_page_marker_present", **evidence)
            return False, "سایت صفحه‌ی ورود نشان داد؛ کوکی منقضی شده است — «/market» را بزن."
        if has_logged_in_marker:
            # Only an explicit logged-in marker proves the session, so only then may
            # rotated cookies be written back (see _persist_refreshed_session).
            self._session_proven = True
            _record_verify(self, True, "logged_in_marker_present", **evidence)
            return True, "وارد حساب کاربری شدیم ✅"
        if _looks_like_login_page(html, auth):
            self._invalidate_expired_session()
            _record_verify(self, False, "login_form_detected", **evidence)
            return False, "سایت فرم ورود نشان داد؛ کوکی/رمز معتبر نیست — «/market» را بزن."
        previously_verified = bool(getattr(getattr(self, "credentials", None), "verified", False))
        differential_proof_allowed = bool(
            getattr(self, "allow_differential_proof", False) or previously_verified
        )
        if differential_proof_allowed and last_status < 400:
            # A fresh browser login or previously verified cookie may use the
            # comparison for SPA shells without server-rendered account markers.
            # The anonymous request must be explicitly denied or redirected to login.
            rejected, probe = await self._anonymous_rejected(checked_path)
            evidence.update(probe)
            if rejected:
                self._session_proven = True
                _record_verify(self, True, "accepted_by_anonymous_comparison", **evidence)
                return True, "نشست پذیرفته شد: صفحه با کوکی باز می‌شود ولی بدون آن به صفحهٔ ورود می‌رود ✅"
            if previously_verified and probe.get("anonymous_probe_timeout"):
                # A stored, previously verified cookie is not expired merely because
                # this cycle's anonymous comparison hit a transport error. A new
                # browser login still needs affirmative proof before it can be trusted.
                evidence["anonymous_comparison"] = "unavailable"
                _record_verify(self, False, "anonymous_probe_unavailable", **evidence)
                return (
                    False,
                    "بررسی موقت نشست به‌دلیل خطای ارتباطی در درخواست ناشناس کامل نشد؛ "
                    "این خطا به‌تنهایی انقضای کوکی را ثابت نمی‌کند و در چرخهٔ بعد دوباره بررسی می‌شود.",
                )
            evidence["anonymous_comparison"] = "inconclusive"
        if auth.get("require_auth_markers"):
            _record_verify(self, False, "no_logged_in_marker_found", **evidence)
            return (
                False,
                "صفحه باز شد، اما نشانه‌ی مشخص ورود به حساب پیدا نشد؛ برای جلوگیری از ارسال اشتباه، کوکی را در «/market» دوباره ثبت و سپس «/test» را اجرا کن.",
            )
        _record_verify(self, True, "inconclusive_accepted", **evidence)
        return True, "صفحه باز شد و نشانه‌ی «ورود لازم است» نداشت (وضعیت قطعی نیست)."

    # --------------------------------------------------- account id / list url
    async def _session_user_id(self) -> int | None:
        """The id of the account the saved session belongs to.

        The Bearer token's own ``sub`` answers this: it is the site's account
        id and needs no page to be rendered. Only when no token was captured
        (or on a site without the ``api`` block) does the older JSON endpoint
        still answer. An expired token is a hard error, never an empty run.
        """
        now = time.monotonic()
        if self._user_id_at and now - self._user_id_at < _USER_ID_CACHE_SECONDS:
            return self._user_id_cache
        stored_token = str(getattr(self.credentials, "token", None) or "").strip()
        if stored_token and not self.bearer_token():
            raise ListSourceConfigError(_TOKEN_EXPIRED)
        claims = self.token_claims()
        user_id = claims.user_id if claims else None
        if user_id is None:
            user_id = await self._user_id_from_profile_api()
        if user_id is None and not self.api_settings():
            # Sites without a JSON API ask their own profile for a page fallback.
            user_id = await self._user_id_from_logged_in_page()
        if user_id is None and stored_token:
            raise ListSourceConfigError(_TOKEN_EXPIRED)
        self._user_id_cache = user_id
        self._user_id_at = now
        log.debug(
            "[USER-ID][SESSION] source=%s outcome=%s",
            self.name,
            "found" if user_id is not None else "not_found",
        )
        return user_id

    async def _user_id_from_profile_api(self) -> int | None:
        """Ask the site's own ``users/me`` reply who this session belongs to."""
        list_cfg = self.settings.get("list") or {}
        endpoint = str(list_cfg.get("user_id_endpoint") or "").strip()
        if not endpoint:
            return None
        cookies = self.cookies()
        if not cookies:
            log.debug("[USER-ID][API] source=%s outcome=no_saved_session", self.name)
            return None
        try:
            client = await self.client()
            response = await client.get(
                endpoint,
                cookies=cookies,
                headers={"accept": "application/json", "referer": self.base_url + "/"},
            )
        except httpx.HTTPError as exc:
            log.debug(
                "[USER-ID][API] source=%s outcome=network_error error_type=%s", self.name, type(exc).__name__
            )
            return None
        if response.status_code != 200:
            log.debug("[USER-ID][API] source=%s outcome=http_%s", self.name, response.status_code)
            return None
        try:
            payload = response.json()
        except ValueError:
            log.debug("[USER-ID][API] source=%s outcome=not_json", self.name)
            return None
        user_id = parser.user_id_from_json(payload)
        log.debug("[USER-ID][API] source=%s outcome=%s", self.name, "found" if user_id else "no_id_in_reply")
        return user_id

    async def _user_id_from_logged_in_page(self) -> int | None:
        """Fallback: the account id from a logged-in page, as the site profile reads it."""
        auth = self.settings.get("auth") or {}
        path = str(auth.get("check_path") or "/dashboard")
        try:
            html = await self.get_html(path)
        except Exception as exc:  # noqa: BLE001 - a missing session must not break the run here
            log.debug(
                "[USER-ID][PAGE] source=%s outcome=unavailable error_type=%s", self.name, type(exc).__name__
            )
            return None
        user_id = self.site_profile.account_id_from_page(html)
        log.debug("[USER-ID][PAGE] source=%s outcome=%s", self.name, "found" if user_id else "no_account_id")
        return user_id

    # ------------------------------------------------- proposals / own bids
    def proposal_settings(self) -> ProposalSettings | None:
        """The `proposal:` block, or None when the site does not configure it."""
        cfg = self.settings.get("proposal")
        if not isinstance(cfg, dict) or not cfg:
            return None
        return ProposalSettings.from_settings(cfg)

    def proposal_plan(
        self, project: Project, amount: int, days: int | None, text: str
    ) -> ProposalPlan | None:
        """Every value the form will get, already checked (None = not configured)."""
        settings = self.proposal_settings()
        if settings is None:
            return None
        raw = project.raw or {}
        return build_proposal_plan(
            settings,
            project,
            base_amount=amount,
            base_days=days,
            base_description=text,
            name=str(getattr(self.config.profile, "first_name", "") or ""),
            already_bid=bool(raw.get("already_bid")),
            text_issues=self.site_profile.proposal_text_issues,
        )

    # --------------------------------------------------------- proposal quota
    def _sent_key(self) -> str:
        from datetime import date

        return f"proposal.sent.{self.name}.{date.today().isoformat()}"

    def _sent_today(self) -> int:
        try:
            from ..settings_store import get_store

            return int(get_store().get(self._sent_key()) or 0)
        except Exception:  # noqa: BLE001 - a missing counter must not block
            return 0

    def _proposal_quota_refusal(self) -> str:
        """Persian reason when this run/day already sent the maximum (empty = allowed)."""
        settings = self.proposal_settings()
        if settings is None:
            return ""
        if settings.max_per_run > 0 and self._sent_this_run >= settings.max_per_run:
            return (
                f"سقف پیشنهاد این اجرا ({settings.max_per_run}) پر شده است؛ "
                "پیشنهاد بیشتری در این دور فرستاده نمی‌شود."
            )
        if settings.max_per_day > 0 and self._sent_today() >= settings.max_per_day:
            return (
                f"سقف پیشنهاد امروز ({settings.max_per_day}) پر شده است؛ پیشنهاد بیشتری امروز فرستاده نمی‌شود."
            )
        return ""

    def note_proposal_sent(self) -> None:
        """Count a confirmed submission against the run and day limits."""
        self._sent_this_run += 1
        try:
            from ..settings_store import get_store

            store = get_store()
            store.set(self._sent_key(), self._sent_today() + 1)
        except Exception:  # noqa: BLE001 - counting must never fail a real send
            pass

    async def own_bid_project_ids(self) -> set[str]:
        """Ids this account already bid on, from the site's own bids endpoint."""
        cfg = self.api_settings()
        path = str(cfg.get("my_bids_path") or "").strip()
        if not path or not self.bearer_token():
            return set()
        now = time.monotonic()
        if self._own_bids_at and now - self._own_bids_at < _OWN_BIDS_CACHE_SECONDS:
            return set(self._own_bids_cache)
        payload = await self.api_get_json(path)
        ids = self.site_profile.own_bid_ids(payload) if payload is not None else set()
        self._own_bids_cache = set(ids)
        if payload is not None:
            self._own_bids_at = now
        log.info(
            "[MARKET][OWN-BIDS] source=%s bids=%s outcome=%s",
            self.name,
            len(ids),
            "ok" if payload is not None else "unavailable",
        )
        return ids

    async def _drop_own_bids(self, projects: list[Project]) -> list[Project]:
        """Never bid twice on the same project: drop ids found in ``my bids``."""
        list_cfg = self.settings.get("list") or {}
        if list_cfg.get("skip_own_bids", True) is False:
            return projects
        own = await self.own_bid_project_ids()
        if not own:
            return projects
        kept: list[Project] = []
        skipped = 0
        for project in projects:
            if str(project.external_id) in own:
                skipped += 1
                log.info(
                    "[MARKET][SKIP-OWN-BID] source=%s id=%s reason=already_bid",
                    self.name,
                    project.external_id,
                )
                continue
            kept.append(project)
        if skipped:
            log.info(
                "[MARKET][SKIP-OWN-BID] source=%s skipped=%s remaining=%s",
                self.name,
                skipped,
                len(kept),
            )
        return kept

    def _stamp_site_skill_filter(self, projects: list[Project], user_id: int) -> list[Project]:
        """Mark a site-filtered list and log why each project is kept.

        Every card here came from the site's own filter for this profile. The
        local skill check is still computed, but only as a soft flag in the log:
        it must never drop a project the site already picked.
        """
        from ..filters import ProjectFilter

        profile = self.config.profile
        skills = getattr(profile, "skills_all", None)
        if skills is None:
            skills = getattr(profile, "stack", []) or []
        local = ProjectFilter(
            self.config.filters,
            profile_skills=list(skills),
            profile_role=str(getattr(profile, "role", "") or ""),
        )
        for project in projects:
            raw = dict(project.raw or {})
            raw["list_skill_filter"] = "site"
            raw["list_skill_filter_user_id"] = user_id
            project.raw = raw
            matched, profile_skill, project_skill = local.match_skill(project)
            log.info(
                "[MARKET][SKILL-FILTER] source=%s id=%s decision=keep mode=site "
                "reason=site_list_trusted local_match=%s profile_skill=%r project_skill=%r",
                self.name,
                project.external_id,
                "yes" if matched else "no",
                profile_skill,
                project_skill,
            )
        return projects

    async def _search_target(self) -> SearchTarget:
        """The list URL for this run and where its account id came from.

        Order of preference:

        1. ``list.search_url`` with an id in it — used exactly as written, and
           no session is needed at all (the id in the URL is the filter).
        2. ``list.search_url`` without an id — the session id is appended.
        3. No ``search_url`` — the session id is filled into
           ``list.search_url_template`` (``{user_id}``).
        4. Nothing works — a clear Persian error, never an empty run.

        A source with neither a ``search_url`` nor a template (every site but
        Ponisha today) simply reads ``list.path`` as before and never looks at
        the session.
        """
        list_cfg = dict(self.settings.get("list") or {})
        param = str(list_cfg.get("user_id_param") or "")
        configured = list_cfg.get("search_url")
        if isinstance(configured, str) and configured.strip():
            target, url = list_request_target({"search_url": configured}, self.base_url)
            user_id = search_url_user_id(url, param)
            if user_id is not None:
                return SearchTarget(target, url, user_id, "config")
            session_id = await self._session_user_id()
            if session_id is None:
                raise ListSourceConfigError(_NO_USER_ID_IN_CONFIGURED_URL.format(param=param))
            built = with_user_id_param(url, session_id, param)
            return SearchTarget(built, built, session_id, "session")
        template = str(list_cfg.get("search_url_template") or "").strip()
        if not template:
            # Plain listing (no profile-filtered search page configured).
            target, url = list_request_target(list_cfg, self.base_url)
            return SearchTarget(target, url, None, "-")
        session_id = await self._session_user_id()
        if session_id is None:
            raise ListSourceConfigError(_NO_USER_ID)
        built = (
            template.replace("{user_id}", str(session_id))
            if "{user_id}" in template
            else with_user_id_param(template, session_id, param)
        )
        target, url = list_request_target({"search_url": built}, self.base_url)
        return SearchTarget(target, url, session_id, "session")

    # -------------------------------------------------------------- health
    async def check_listing(self) -> ListingCheck:
        """Read the list URL `fetch_projects()` reads and report what happened.

        This answers "can I read the project list?" and never looks at the
        dashboard. The result carries the URL, HTTP status, project count and
        where the account id came from, so a failed check can be diagnosed from
        the log alone.
        """
        list_cfg = dict(self.settings.get("list") or {})
        try:
            search = await self._search_target()
        except ListSourceConfigError as exc:
            return ListingCheck(False, str(exc), reason_code="listing_no_user_id")
        except Exception as exc:  # noqa: BLE001 - a broken URL must be reported, not raised
            return ListingCheck(
                False,
                f"نشانی لیست پروژه‌ها ساخته نشد: {exc}",
                reason_code="listing_url_error",
            )
        self._last_get_status = 0
        self._last_get_final_url = ""
        try:
            html = await self.get_html(search.target)
        except Exception as exc:  # noqa: BLE001 - health must return a verdict
            status = int(getattr(self, "_last_get_status", 0) or 0)
            return ListingCheck(
                False,
                f"دسترسی به لیست پروژه‌ها ناموفق بود: {exc}",
                url=search.url,
                status=status,
                user_id=search.user_id,
                user_id_source=search.user_id_source,
                reason_code="listing_login_redirect" if status in (401, 403) else "listing_unreachable",
            )
        status = int(getattr(self, "_last_get_status", 0) or 0)
        final_path = urlsplit(str(getattr(self, "_last_get_final_url", "") or "")).path.casefold()
        if status in (401, 403) or re.search(r"/(?:login|signin|sign-in)(?:/|$)", final_path):
            return ListingCheck(
                False,
                "نشانی لیست پروژه‌ها به صفحه‌ی ورود رفت؛ نشست همین سایت را از /market دوباره وصل کن.",
                url=search.url,
                status=status,
                user_id=search.user_id,
                user_id_source=search.user_id_source,
                reason_code="listing_login_redirect",
            )
        web_session_state = ""
        web_session_evidence = ""
        session_check = getattr(self.site_profile, "session_state", None)
        if callable(session_check):
            auth_state = session_check(html, self.settings.get("auth") or {})
            if isinstance(auth_state, dict):
                web_session_state = str(auth_state.get("state") or "")
                web_session_evidence = str(auth_state.get("evidence") or "")

        projects = parser.parse_list_page(html, list_cfg, self.name, self.base_url)
        projects = self.site_profile.apply_list_rows(html, projects, self.name, self.base_url)
        if not projects:
            return ListingCheck(
                False,
                "صفحه لیست باز شد اما هیچ پروژه‌ای تشخیص داده نشد "
                "(سلکتورها را با «bidpilot inspect» بررسی کنید).",
                url=search.url,
                status=status,
                user_id=search.user_id,
                user_id_source=search.user_id_source,
                reason_code="listing_empty",
                web_session_state=web_session_state,
                web_session_evidence=web_session_evidence,
            )
        return ListingCheck(
            True,
            f"{len(projects)} پروژه در صفحه اول پیدا شد.",
            len(projects),
            url=search.url,
            status=status,
            user_id=search.user_id,
            user_id_source=search.user_id_source,
            reason_code="listing_ok",
            web_session_state=web_session_state,
            web_session_evidence=web_session_evidence,
        )

    async def healthcheck(self) -> tuple[bool, str]:
        """The list URL decides this; the account page is never consulted."""
        check = await self.check_listing()
        return check.ok, check.detail

    # -------------------------------------------------------- AI discovery
    def discovery_settings(self) -> dict[str, Any]:
        cfg = self.settings.get("discovery")
        return cfg if isinstance(cfg, dict) else {}

    def discovery_mode(self) -> str:
        mode = str(self.discovery_settings().get("mode") or "auto").strip().lower()
        if mode == "selectors_first":
            # verified CSS selectors first (fast, exact budget, no AI key); AI only if they find nothing
            return "selectors" if getattr(self, "_selectors_pass", False) else "auto"
        return mode if mode in {"ai", "selectors", "auto", "off"} else "auto"

    def _discovery_providers(self) -> list[Any]:
        """The same free-provider chain the proposals use (key required)."""
        llm = self.config.llm
        if not getattr(llm, "enabled", False):
            return []
        try:
            return resolve_chain(llm, self.secrets.llm_keys, self.secrets.llm_api_key)
        except Exception as exc:  # broken llm config must not break fetching
            log.debug("%s: no discovery provider (%s)", self.name, exc)
            return []

    def ai_discovery_enabled(self) -> bool:
        mode = self.discovery_mode()
        if mode in {"selectors", "off"}:
            log.debug("[DISCOVERY][DISABLED] source=%s reason=mode_%s", self.name, mode)
            return False

        remaining = self._discovery_blocked_until - time.monotonic()
        if remaining > 0:
            log.debug(
                "[DISCOVERY][DISABLED] source=%s reason=failure_cooldown remaining_seconds=%.1f",
                self.name,
                remaining,
            )
            return False

        providers = self._discovery_providers()
        if not providers:
            log.warning(
                "[DISCOVERY][DISABLED] source=%s reason=no_llm_provider llm_enabled=%s "
                "any_api_key_configured=%s",
                self.name,
                bool(getattr(self.config.llm, "enabled", False)),
                bool(self.secrets.llm_keys or self.secrets.llm_api_key),
            )
            return False
        return True

    def _route_store(self):
        from pathlib import Path

        from ..sitepath.route_profile import RouteProfileStore

        return RouteProfileStore(Path(getattr(self.config, "data_dir", "data")) / "sitepaths")

    def _remember_route(self, result: Any, known: Any) -> None:
        """Keep where the projects live and how their budget is printed, for every later run."""
        try:
            if not result.list_url:
                return
            from ..sitepath.route_profile import RouteProfile, sanitize_list_url

            path, personal = sanitize_list_url(result.list_url)
            same = known is not None and (
                known.list_path,
                known.budget_where,
                known.currency,
            ) == (path, result.budget_where, result.currency)
            if same:
                return
            saved = self._route_store().save_candidate(
                RouteProfile(
                    site=self.name,
                    list_path=path,
                    budget_where=result.budget_where or "detail",
                    currency=result.currency,
                    currency_assumed=result.currency_assumed,
                    personal_params=personal,
                    owner_id=str(self._playbook_owner_id or ""),
                )
            )
            log.info(
                "[ROUTE] source=%s learned list_path=%s budget_where=%s currency=%s assumed=%s "
                "dropped_personal_params=%s saved=%s",
                self.name,
                path,
                result.budget_where,
                result.currency,
                result.currency_assumed,
                personal,
                saved,
            )
        except Exception:  # noqa: BLE001 - remembering a route must never break a scan
            log.warning("[ROUTE] source=%s could not save the learned route", self.name, exc_info=True)

    async def _discover_with_ai(self) -> list[Project]:
        """Let the model read the site (inside this account) and bring back projects."""
        providers = self._discovery_providers()
        if not providers:
            raise DiscoveryError("هوش مصنوعی برای جست‌وجو در سایت تنظیم نشده است.")
        cfg = self.discovery_settings()
        failures: list[str] = []
        log.info(
            "[DISCOVERY][START] source=%s providers=%s seeds=%s max_steps=%s "
            "max_detail_pages=%s max_projects=%s log_extraction_details=%s",
            self.name,
            [provider.id for provider in providers],
            cfg.get("seed_paths") or ["/"],
            cfg.get("max_steps") or MAX_STEPS,
            cfg.get("max_detail_pages") or MAX_DETAIL_PAGES,
            cfg.get("max_projects") or MAX_PROJECTS,
            bool(cfg.get("log_extraction_details")),
        )
        for provider in providers:
            log.info(
                "[DISCOVERY][PROVIDER] source=%s provider=%s model=%s",
                self.name,
                provider.id,
                getattr(provider, "model", None) or self.config.llm.model,
            )
            client = build_client(provider, self.config.llm)
            budget = int(cfg.get("tokens_per_minute") or 0)
            if budget:
                client.tokens_per_minute = budget
            self._llm_clients.append(client)
            seeds = [str(p) for p in (cfg.get("seed_paths") or ["/"])]
            known_route = self._route_store().usable(self.name, self._playbook_owner_id)
            if known_route is not None:
                seeds = [known_route.list_path, *[p for p in seeds if p != known_route.list_path]]
                log.info(
                    "[ROUTE] source=%s start_from=%s verified=%s budget_where=%s currency=%s",
                    self.name,
                    known_route.list_path,
                    known_route.verified,
                    known_route.budget_where,
                    known_route.currency,
                )
            agent = DiscoveryAgent(
                source_name=self.name,
                base_url=self.base_url,
                fetch=self.get_html,
                llm=client,
                profile=self.config.profile,
                brief=str(cfg.get("brief") or ""),
                seed_paths=seeds,
                max_steps=int(cfg.get("max_steps") or MAX_STEPS),
                max_detail_pages=int(cfg.get("max_detail_pages") or MAX_DETAIL_PAGES),
                max_projects=int(cfg.get("max_projects") or MAX_PROJECTS),
                page_delay=float(cfg.get("page_delay_seconds") or 0),
            )
            try:
                result = await agent.discover()
            except Exception as exc:
                failures.append(f"{provider.id}: {exc}")
                log.warning("%s: AI discovery via %s failed: %s", self.name, provider.id, exc)
                continue
            self.last_discovery = result
            self._discovery_blocked_until = 0.0
            log.info(
                "[DISCOVERY][RESULT] source=%s provider=%s projects=%s pages_read=%s "
                "llm_calls=%s visited=%r notes=%r",
                self.name,
                provider.id,
                len(result.projects),
                result.pages_read,
                result.llm_calls,
                result.visited,
                result.notes,
            )
            for project in result.projects:
                log.debug(
                    "[DISCOVERY][PROJECT] source=%s id=%s title=%r url=%s "
                    "budget=%r raw_budget_text=%r skills=%r deadline=%r description_chars=%s",
                    project.source,
                    project.external_id,
                    project.title,
                    project.url,
                    project.budget.model_dump() if project.budget else None,
                    (project.raw or {}).get("budget_text", ""),
                    project.skills,
                    project.employer_deadline,
                    len(project.description or ""),
                )
            if result.projects:
                self.last_discovery_error = ""
                self._remember_route(result, known_route)
                return result.projects
            log.warning(
                "[DISCOVERY][EMPTY] source=%s provider=%s visited=%r notes=%r "
                "The model finished without extracting any projects.",
                self.name,
                provider.id,
                result.visited,
                result.notes,
            )
            failures.append(f"{provider.id}: هیچ پروژه‌ای پیدا نشد")
        self.last_discovery_error = "؛ ".join(failures) or "جست‌وجوی هوشمند نتیجه نداد"
        cooldown = float(cfg.get("failure_cooldown_seconds", 900) or 0)
        if cooldown:
            self._discovery_blocked_until = time.monotonic() + cooldown
            log.info(
                "%s: AI discovery paused for %ss after a failure (selectors keep working)",
                self.name,
                int(cooldown),
            )
        raise DiscoveryError(self.last_discovery_error)

    # ------------------------------------------------------------- fetching
    async def fetch_projects(self) -> list[Project]:
        # A broken list URL must be reported as a configuration error, not as
        # "no projects today" (and not as a reason to spend AI tokens).
        list_cfg = dict(self.settings.get("list") or {})
        configured = list_cfg.get("search_url")
        if isinstance(configured, str) and configured.strip():
            list_request_target({"search_url": configured}, self.base_url)
        if str(
            self.discovery_settings().get("mode") or ""
        ).strip().lower() == "selectors_first" and not getattr(self, "_selectors_pass", False):
            self._selectors_pass = True
            try:
                found = await self.fetch_projects()
            except ListSourceConfigError:
                raise  # a missing/broken list URL needs the user, not the model
            except Exception as exc:  # noqa: BLE001 - fall back to AI below
                log.info("[FETCH][SELECTORS-FIRST] source=%s failed: %s", self.name, exc)
                found = []
            finally:
                self._selectors_pass = False
            if found:
                log.info(
                    "[FETCH][SELECTORS-FIRST] source=%s projects=%s (AI not needed)", self.name, len(found)
                )
                return found
            log.info("[FETCH][SELECTORS-FIRST] source=%s found nothing; trying AI discovery", self.name)
        return await self._fetch_projects_impl()

    async def _fetch_projects_impl(self) -> list[Project]:
        # A marketplace under global login-path repair is fully paused in LIVE mode:
        # do not keep polling it or feed stale projects to the bidder.
        if bool(getattr(getattr(self.config, "runtime", None), "live", False)):
            gate_ok, gate_message = self._verified_login_gate()
            if not gate_ok:
                self.last_discovery_error = gate_message
                log.info("[FETCH][SITE-PAUSED] source=%s reason=%r", self.name, gate_message)
                return []
        mode = self.discovery_mode()
        ai_enabled = self.ai_discovery_enabled()
        cfg = self.discovery_settings()
        log.debug(
            "[FETCH][START] source=%s base_url=%s mode=%s ai_enabled=%s log_extraction_details=%s",
            self.name,
            self.base_url,
            mode,
            ai_enabled,
            bool(cfg.get("log_extraction_details")),
        )
        if ai_enabled:
            reuse = float(cfg.get("reuse_seconds", 600) or 0)
            if self._last_projects and (time.monotonic() - self._last_fetch_at) < reuse:
                log.debug("%s: reusing the last AI discovery (%ss old)", self.name, reuse)
                return list(self._last_projects)
            try:
                found = await self._discover_with_ai()
                found.sort(key=lambda p: (p.published_at is not None, p.published_at), reverse=True)
                log.info("%s: %s projects discovered by AI", self.name, len(found))
                self._last_projects = list(found)
                self._last_fetch_at = time.monotonic()
                return found
            except Exception as exc:
                # the model is a helper, not a single point of failure
                log.warning("%s: AI discovery failed (%s); using selectors", self.name, exc)
                if self.last_discovery is not None:
                    log.warning(
                        "[DISCOVERY][FALLBACK] source=%s error=%r visited=%r notes=%r",
                        self.name,
                        str(exc),
                        self.last_discovery.visited,
                        self.last_discovery.notes,
                    )
                self.last_discovery_error = str(exc)
        else:
            log.debug(
                "[FETCH][AI-BYPASSED] source=%s mode=%s reason=see_DISCOVERY_DISABLED",
                self.name,
                mode,
            )

        list_cfg = dict(self.settings.get("list") or {})
        list_cfg["_diagnostics"] = bool(cfg.get("log_extraction_details"))
        search = await self._search_target()
        path, list_url = search.target, search.url
        # The site already filtered this list by the profile's skills (the
        # configured user_id_param is in the URL). Its pick is authoritative.
        site_skill_filter = bool(search.user_id)
        page_param = list_cfg.get("page_param", "page")
        max_pages = int(list_cfg.get("max_pages", 1))

        projects: list[Project] = []
        seen: set[str] = set()
        pages_read = 0
        log.debug(
            "[SELECTORS][START] source=%s base_url=%s list_path=%s max_pages=%s "
            "card_selectors=%r detail_mode=%s detail_path=%s",
            self.name,
            self.base_url,
            path,
            max_pages,
            list_cfg.get("card_selectors") or [],
            self.detail_mode(),
            (self.settings.get("detail") or {}).get("path", "{external_id}"),
        )
        # One line per cycle, always at INFO: which list is read (the general
        # listing or a search page the site already filtered for this profile).
        log.info(
            "[MARKET][SEARCH] source=%s url=%s page_param=%s max_pages=%s user_id=%s user_id_source=%s",
            self.name,
            list_url,
            page_param,
            max_pages,
            search.user_id,
            search.user_id_source,
        )
        log.info(
            "[MARKET][SKILL-FILTER] source=%s url=%s user_id=%s mode=%s",
            self.name,
            list_url,
            search.user_id or "-",
            "site" if site_skill_filter else "local",
        )
        if not site_skill_filter:
            log.info(
                "[MARKET][SKILL-FILTER] source=%s mode=local reason=no_site_skill_filter "
                "fallback=profile_skill_name_match",
                self.name,
            )
        for page in range(1, max_pages + 1):
            page_target = path if page == 1 else with_page_param(path, page_param, page)
            try:
                log.debug(
                    "[SELECTORS][GET-LIST] source=%s requested=%s",
                    self.name,
                    urljoin(self.base_url + "/", str(page_target).lstrip("/")),
                )
                html = await self.get_html(page_target)
            except Exception as exc:
                if page == 1:
                    detail = str(exc).strip() or type(exc).__name__
                    raise SourceError(f"خطا در دریافت لیست پروژه‌ها: {detail}") from exc
                log.warning("%s page %s failed: %s", self.name, page, exc)
                break
            log.debug(
                "[SELECTORS][LIST-RESPONSE] source=%s requested_path=%s html_chars=%s",
                self.name,
                path,
                len(html or ""),
            )
            pages_read = page
            page_projects = parser.parse_list_page(html, list_cfg, self.name, self.base_url)
            page_projects = self.site_profile.apply_list_rows(html, page_projects, self.name, self.base_url)
            log.debug(
                "[SELECTORS][LIST-PARSED] source=%s page=%s projects=%s",
                self.name,
                page,
                len(page_projects),
            )
            for project in page_projects:
                if project.uid not in seen:
                    seen.add(project.uid)
                    projects.append(project)
            if len(page_projects) < int(list_cfg.get("min_items_per_page", 1)):
                break

        if site_skill_filter:
            projects = self._stamp_site_skill_filter(projects, int(search.user_id or 0))

        # "eager" keeps the historical behaviour (detail page for every card).
        # "on_demand" (preferred) defers detail pages to the pipeline, which
        # only enriches projects that already passed the filters — in the
        # production log that turned 25 detail requests per poll into ~2 and
        # stopped the marketplace from disconnecting us.
        # Skip what this account already bid on, then what the proposal rules
        # refuse before any request: a project with too many bids or a budget
        # under the floor must not cost a detail page or a proposal.
        projects = await self._drop_own_bids(projects)
        plan_settings = self.proposal_settings()
        if plan_settings is not None:
            kept: list[Project] = []
            for project in projects:
                reason = proposal_should_skip(plan_settings, project)
                if reason:
                    log.info(
                        "[MARKET][SKIP-PROPOSAL-RULE] source=%s id=%s reason=%r",
                        self.name,
                        project.external_id,
                        reason,
                    )
                    continue
                kept.append(project)
            projects = kept
        if self.detail_mode() == "eager" and projects:
            projects = await self._attach_details(projects, int(list_cfg.get("detail_concurrency", 3)))

        projects.sort(key=lambda p: (p.published_at is not None, p.published_at), reverse=True)
        log.info(
            "[MARKET][SEARCH-RESULT] source=%s url=%s pages=%s projects=%s",
            self.name,
            list_url,
            pages_read,
            len(projects),
        )
        # Single concise summary for the cycle; per-card details stay at DEBUG
        log.info("📥 %s: %s پروژه دریافت شد", self.name, len(projects))
        for project in projects:
            log.debug(
                "[FETCH][FINAL-PROJECT] source=%s id=%s title=%r url=%s "
                "budget=%r raw_budget_text=%r skills=%r description_chars=%s",
                project.source,
                project.external_id,
                project.title,
                project.url,
                project.budget.model_dump() if project.budget else None,
                (project.raw or {}).get("budget_text", ""),
                project.skills,
                len(project.description or ""),
            )
        return self._stamp_rules(projects)

    requires_bid_status_check = True

    async def check_bid_status(self, project: Project) -> bool | None:
        """Inspect the project page before generating or posting another bid.

        Two deliberate orderings live here:

        * a *freshly cached* detail page (fetched seconds ago by
          :meth:`enrich_project` in this same cycle) is reused instead of
          downloading the identical 300 KB page again;
        * the page's actual bid state is evaluated **before** any
          "JavaScript required" banner: many sites render that banner
          server-side and hide it with JS, so a fully usable page (bid form
          present, state readable) must never be reported as JS-blocked.
          The banner only matters when the state is otherwise unreadable.
        """
        detail_cfg = self.settings.get("detail") or {}
        bid_cfg = self.settings.get("bid") or {}
        page_path = self._detail_path(project)
        html: str | None = None

        reuse_seconds = max(0.0, float(detail_cfg.get("status_reuse_seconds", 120) or 0))
        if reuse_seconds:
            cached = self._detail_html_cache.get(self._detail_cache_key(project, page_path))
            if cached and time.monotonic() - cached[0] <= reuse_seconds:
                html = cached[1]
                log.debug(
                    "[BID][STATUS-CHECK-CACHE-HIT] source=%s id=%s age_seconds=%.1f",
                    self.name,
                    project.external_id,
                    time.monotonic() - cached[0],
                )

        if html is None:
            client = await self.client()
            try:
                page = await client.get(page_path)
            except httpx.HTTPError as exc:
                log.warning(
                    "[BID][STATUS-CHECK] source=%s id=%s outcome=network_error error_type=%s",
                    self.name,
                    project.external_id,
                    type(exc).__name__,
                )
                raise SourceError(f"خطای شبکه هنگام بررسی وضعیت پیشنهاد پروژه: {type(exc).__name__}") from exc

            final_path = urlsplit(str(page.url)).path
            log.debug(
                "[BID][STATUS-CHECK-RESPONSE] source=%s id=%s status=%s final_path=%s html_chars=%s",
                self.name,
                project.external_id,
                page.status_code,
                final_path,
                len(page.text or ""),
            )
            if page.status_code in (401, 403) or re.search(
                r"/(?:login|signin|sign-in|auth/login)(?:/|$)", final_path, re.IGNORECASE
            ):
                raise AuthenticationRequiredError(
                    "نشست منقضی شده است؛ برای جلوگیری از ارسال تکراری وضعیت پیشنهاد بررسی نشد."
                )
            if page.status_code >= 400:
                raise SourceError(
                    f"صفحه پروژه برای بررسی وضعیت پیشنهاد قابل دریافت نبود (HTTP {page.status_code})."
                )
            html = page.text

        state = parser.detect_existing_bid(html, bid_cfg)
        if state is None:
            snippet = parser.javascript_requirement_snippet(html)
            if snippet:
                raise JavaScriptRequiredError(_javascript_required_message(snippet))
        outcome = "already_submitted" if state is True else "not_submitted" if state is False else "unknown"
        # Only log already_submitted at INFO (actionable); not_submitted is noise for 20+ cards
        if state is True:
            log.info("[BID] %s:%s — قبلاً پیشنهاد داده‌ایم ✓", self.name, project.external_id)
        else:
            log.debug(
                "[BID][STATUS-CHECK] source=%s id=%s outcome=%s", self.name, project.external_id, outcome
            )
        return state

    # --------------------------------------------------------- detail pages
    def detail_mode(self) -> str:
        """``eager`` (detail for every card) | ``on_demand`` (only candidates) | ``off``."""
        list_cfg = self.settings.get("list") or {}
        # The legacy boolean remains a hard kill-switch for existing overrides.
        if list_cfg.get("fetch_details") is False:
            return "off"
        mode = str(list_cfg.get("detail_mode") or "").strip().lower()
        if mode in {"eager", "on_demand", "off"}:
            return mode
        # Backwards compatibility with configs that only know fetch_details.
        return "eager" if list_cfg.get("fetch_details", True) else "off"

    def _detail_path(self, project: Project) -> str:
        template = (self.settings.get("detail") or {}).get("path", "{external_id}")
        return template.format(external_id=project.external_id, url=project.url)

    @staticmethod
    def _detail_cache_key(project: Project, path: str) -> str:
        return f"{project.external_id}:{path}"

    def _detail_cache_seconds(self) -> float:
        return max(0.0, float((self.settings.get("detail") or {}).get("cache_seconds", 900) or 0))

    def _prune_detail_cache(self) -> None:
        cache_seconds = self._detail_cache_seconds()
        if not cache_seconds:
            self._detail_html_cache.clear()
            return
        now = time.monotonic()
        for key, (cached_at, _) in list(self._detail_html_cache.items()):
            if now - cached_at >= cache_seconds:
                self._detail_html_cache.pop(key, None)

    def _detail_settings(self) -> dict[str, Any]:
        detail_cfg = dict(self.settings.get("detail") or {})
        detail_cfg["_diagnostics"] = bool(self.discovery_settings().get("log_extraction_details"))
        return detail_cfg

    async def _fetch_detail_html(self, project: Project, path: str) -> str | None:
        """Detail HTML from cache or network (with a polite jittered delay)."""
        cache_seconds = self._detail_cache_seconds()
        cache_key = self._detail_cache_key(project, path)
        cached = self._detail_html_cache.get(cache_key) if cache_seconds else None
        if cached and time.monotonic() - cached[0] < cache_seconds:
            log.debug(
                "[SELECTORS][DETAIL-CACHE-HIT] source=%s id=%s age_seconds=%.1f",
                self.name,
                project.external_id,
                time.monotonic() - cached[0],
            )
            return cached[1]
        # A human does not open 25 project pages in the same second; the old
        # zero-delay burst is what earned us server disconnects.
        delay = float((self.settings.get("http") or {}).get("request_delay_seconds", 0) or 0)
        if delay > 0:
            await asyncio.sleep(delay * random.uniform(0.5, 1.5))
        try:
            html = await self.get_html(path)
        except Exception as exc:
            detail = str(exc).strip() or type(exc).__name__
            log.warning(
                "[SELECTORS][DETAIL-FAILED] source=%s id=%s path=%s error_type=%s detail=%r",
                self.name,
                project.external_id,
                self._safe_diagnostic_url(urljoin(self.base_url + "/", path.lstrip("/"))),
                type(exc).__name__,
                detail[:180],
            )
            return None
        if (self._detail_settings() or {}).get("render_on_missing_budget"):
            from .rendered_fetch import html_has_amount, render_public_html

            # The site's embedded data may already hold the amount, so a headless
            # render is only needed when neither source has it.
            has_embedded_budget = self.site_profile.embedded_budget(html, project.external_id) is not None
            if not html_has_amount(html) and not has_embedded_budget:
                rendered = await render_public_html(urljoin(self.base_url + "/", path.lstrip("/")))
                if rendered and html_has_amount(rendered):
                    log.info(
                        "[DETAIL][RENDERED] source=%s id=%s amount found only after JavaScript",
                        self.name,
                        project.external_id,
                    )
                    html = rendered
        if cache_seconds:
            self._detail_html_cache[cache_key] = (time.monotonic(), html)
        return html

    async def _enrich_one(self, project: Project, detail_cfg: dict[str, Any]) -> Project:
        path = self._detail_path(project)
        log.debug(
            "[SELECTORS][GET-DETAIL] source=%s id=%s title=%r project_url=%s "
            "configured_detail_path=%s resolved_request=%s",
            self.name,
            project.external_id,
            project.title,
            project.url,
            path,
            urljoin(self.base_url + "/", path.lstrip("/")),
        )
        html = await self._fetch_detail_html(project, path)
        if html is None:
            return project
        try:
            enriched = parser.enrich_from_detail(
                html,
                project,
                detail_cfg,
                embedded_budget=self.site_profile.embedded_budget,
                title_cleaner=self.site_profile.clean_title,
                description_cleaner=self.site_profile.clean_description,
                proposal_state=self.site_profile.proposal_state,
            )
        except Exception:
            log.exception(
                "[SELECTORS][DETAIL-PARSE-FAILED] source=%s id=%s path=%s",
                self.name,
                project.external_id,
                path,
            )
            return project
        # Some sites put the real project name in <title>, not in an <h1>.
        # The site profile reads it; a profile that does not leaves the title.
        page_title = str(self.site_profile.detail_title(html) or "").strip()
        if page_title and page_title != enriched.title:
            enriched = enriched.model_copy(update={"title": page_title})
        log.debug(
            "[SELECTORS][DETAIL-RESULT] source=%s id=%s title=%r budget_before=%r budget_after=%r",
            self.name,
            project.external_id,
            project.title,
            project.budget.model_dump() if project.budget else None,
            enriched.budget.model_dump() if enriched.budget else None,
        )
        return enriched

    async def enrich_project(self, project: Project) -> Project:
        """On-demand detail fetch for one project that passed the filters."""
        detail_cfg = self._detail_settings()
        if self.detail_mode() == "off":
            enriched = project
        else:
            self._prune_detail_cache()
            enriched = await self._enrich_one(project, detail_cfg)

        if detail_cfg.get("require_project_scope_for_details"):
            raw = dict(enriched.raw or {})
            if not raw.get("detail_scope_found"):
                # Missing/unavailable detail HTML is also an unverified scope:
                # discard AI page-wide fields rather than letting them reach the
                # final filter or proposal generator as if they were project data.
                raw["detail_scope_required"] = True
                raw["detail_scope_found"] = False
                update = {
                    "description": "",
                    "skills": [],
                    "category": None,
                    "employer": None,
                    "employer_deadline": "",
                    "raw": raw,
                }
                # A budget from this project's listing card or from its embedded
                # Embedded page data is independently scoped evidence; failed detail
                # extraction must not erase it with the untrusted page fields.
                if not parser.budget_survives_missing_scope(enriched.raw):
                    update["budget"] = None
                return enriched.model_copy(update=update)
        return self._stamp_rules([enriched])[0]

    async def _attach_details(self, projects: list[Project], concurrency: int) -> list[Project]:
        """Eager mode: detail page for every card (legacy; prefer on_demand)."""
        detail_cfg = self._detail_settings()
        self._prune_detail_cache()
        semaphore = asyncio.Semaphore(max(1, concurrency))

        async def enrich(project: Project) -> Project:
            async with semaphore:
                return await self._enrich_one(project, detail_cfg)

        return list(await asyncio.gather(*(enrich(p) for p in projects)))

    # -------------------------------------------------------------- bidding
    def _apply_js_cookies(self, client: httpx.AsyncClient, html: str, page_url: str) -> None:
        """Replay static ``document.cookie`` assignments found in the page."""
        cookies = parser.extract_js_cookie_assignments(html)
        if not cookies:
            return
        host = urlsplit(page_url).hostname or ""
        for name, value in cookies.items():
            try:
                client.cookies.set(name, value, domain=host)
            except Exception:  # a mock/minimal client must not break bidding
                log.debug("[BID][JS-COOKIES] could not set cookie %s", name)
        log.info(
            "[BID][JS-COOKIES] source=%s applied_names=%r host=%s",
            self.name,
            sorted(cookies),
            host,
        )

    async def _follow_proposal_cta(
        self,
        client: httpx.AsyncClient,
        html: str,
        page_url: str,
        bid_cfg: dict[str, Any],
        project: Project,
    ) -> tuple[Any, dict[str, Any], str] | None:
        """GET the proposal call-to-action target once and look for the real form there."""
        cta_url = parser.find_proposal_cta_url(html, page_url)
        if not cta_url or urlsplit(cta_url).path == urlsplit(page_url).path:
            return None
        log.info(
            "[BID][CTA-FOLLOW] source=%s id=%s cta_path=%s",
            self.name,
            project.external_id,
            urlsplit(cta_url).path,
        )
        try:
            cta_page = await client.get(
                cta_url,
                headers={"Referer": page_url, "X-Requested-With": "XMLHttpRequest"},
            )
        except httpx.HTTPError as exc:
            log.warning(
                "[BID][CTA-FOLLOW] source=%s id=%s outcome=network_error error_type=%s",
                self.name,
                project.external_id,
                type(exc).__name__,
            )
            return None
        if cta_page.status_code >= 400:
            log.warning(
                "[BID][CTA-FOLLOW] source=%s id=%s outcome=http_%s",
                self.name,
                project.external_id,
                cta_page.status_code,
            )
            return None
        self._apply_js_cookies(client, cta_page.text, str(cta_page.url))
        form, payload = parser.find_bid_form(cta_page.text, bid_cfg)
        if form is None:
            return None
        return form, payload, str(cta_page.url)

    def _playbook_mode(self) -> str:
        mode = str((self.settings.get("bid") or {}).get("playbook", "auto")).strip().lower()
        return "off" if mode in {"off", "false", "no", "0"} else "auto"

    def _playbook_llm(self) -> Any | None:
        """Create a chain on this user's configured providers; never share API keys."""
        providers = self._discovery_providers()
        if not providers:
            return None
        clients: list[tuple[str, Any]] = []
        for provider in providers:
            try:
                client = build_client(provider, self.config.llm)
            except Exception as exc:  # noqa: BLE001 - try the next configured provider
                log.warning(
                    "[PLAYBOOK][LLM-INIT] source=%s provider=%s error_type=%s",
                    self.name,
                    provider.id,
                    type(exc).__name__,
                )
                continue
            self._llm_clients.append(client)
            clients.append((provider.id, client))
        if not clients:
            return None
        return clients[0][1] if len(clients) == 1 else _PlaybookLLMChain(clients)

    async def submit_bid(
        self,
        project: Project,
        proposal: Proposal,
        amount: int,
        delivery_days: int | None,
    ) -> SubmissionResult:
        """Built-in flow, the shared AI-learned site path, and self-healing between them."""
        bid_cfg = self.settings.get("bid") or {}
        if getattr(type(self), "_bidpilot_custom_marketplace", False):
            trusted_bid = (getattr(type(self), "default_settings", {}) or {}).get("bid") or {}
            # Existing source objects may outlive an admin approval callback;
            # refresh only server-owned critical fields from the class defaults.
            bid_cfg = dict(bid_cfg)
            for key in (
                "enabled",
                "disabled_reason",
                "browser_submit",
                "form_selectors",
                "fields",
                "success_text_contains",
            ):
                if key in trusted_bid:
                    bid_cfg[key] = trusted_bid[key]
                else:
                    bid_cfg.pop(key, None)
            self.settings["bid"] = bid_cfg
            if trusted_bid.get("enabled") is not True:
                reason = str(trusted_bid.get("disabled_reason") or "").strip()
                detail = f" جزئیات بررسی: {reason}" if reason else ""
                return self.fail(
                    "ارسال پیشنهاد برای این سایت با مجوز مدیر فعال نشده است؛ سایت فقط برای مشاهده فعال است."
                    + detail
                )
        if bid_cfg.get("enabled") is False:
            reason = str(bid_cfg.get("disabled_reason") or "").strip()
            detail = f" جزئیات بررسی: {reason}" if reason else ""
            return self.fail(
                "ارسال پیشنهاد برای این سایت غیرفعال است؛ فرم و نتیجهٔ ارسال هنوز به‌صورت امن "
                "اعتبارسنجی نشده‌اند. این سایت فعلاً فقط برای مشاهدهٔ پروژه‌ها فعال است." + detail
            )
        # The admin kill switch takes precedence; when bidding is otherwise allowed,
        # require this exact user's tested session and the shared route before any fallback.
        gate_ok, gate_message = self._verified_login_gate()
        if not gate_ok:
            return self.fail(gate_message)
        # Every value is decided and checked in plain code before a browser
        # opens: an amount outside the project range, a bad delivery time or a
        # proposal text with contact details is refused here, not on the site.
        plan = self.proposal_plan(
            project, amount, delivery_days, getattr(proposal, "text", "") if proposal is not None else ""
        )
        if plan is not None:
            quota_reason = self._proposal_quota_refusal()
            if quota_reason:
                log.info(
                    "[BID][QUOTA] source=%s id=%s reason=%r",
                    self.name,
                    project.external_id,
                    quota_reason,
                )
                return SubmissionResult(
                    status=SubmissionStatus.SKIPPED,
                    message=quota_reason,
                    payload_debug={"quota_refused": True},
                )
            if plan.errors:
                message = "پیشنهاد فرستاده نشد: " + " ".join(dict.fromkeys(plan.errors))
                log.warning(
                    "[BID][PLAN-REFUSED] source=%s id=%s errors=%s",
                    self.name,
                    project.external_id,
                    len(plan.errors),
                )
                return SubmissionResult(
                    status=SubmissionStatus.SKIPPED,
                    message=message,
                    payload_debug={"plan_refused": True, "errors": plan.errors[:6]},
                )
            amount, delivery_days = plan.amount, plan.days
            proposal = proposal.model_copy(update={"text": plan.description})
            log.info(
                "[BID][PLAN] source=%s id=%s amount=%s days=%s text_chars=%s featured=%s milestones=%s",
                self.name,
                project.external_id,
                plan.amount,
                plan.days,
                len(plan.description),
                plan.featured,
                plan.milestones,
            )
        if self._playbook_mode() == "off":
            builtin = await self._submit_bid_builtin(project, proposal, amount, delivery_days)
            if getattr(builtin, "status", None) is SubmissionStatus.SUBMITTED:
                self.note_proposal_sent()
            return builtin
        from ..sitepath import get_manager

        detail_path = (self.settings.get("detail") or {}).get("path", "{external_id}")
        page_url = urljoin(
            self.base_url, detail_path.format(external_id=project.external_id, url=project.url)
        )
        try:
            if not self.credentials_present():
                await self.login()
            if not self.credentials_present():
                raise RuntimeError("no credentials")
            cookies = (await self.client()).cookies
        except Exception:  # noqa: BLE001 - builtin flow will report the real problem
            return await self._submit_bid_builtin(project, proposal, amount, delivery_days)
        common = {
            "page_url": page_url,
            "base_url": self.base_url,
            "cookies": cookies,
            "user_agent": self.config.runtime.user_agent,
            "bid_cfg": {**bid_cfg, "browser_debug": bid_cfg.get("browser_debug", _diagnostics_on())},
            "auth_cfg": self.settings.get("auth") or {},
        }
        outcome = await get_manager(getattr(self.config, "data_dir", "data")).submit(
            site=self.name,
            owner_id=self._playbook_owner_id,
            legacy=lambda: self._submit_bid_builtin(project, proposal, amount, delivery_days),
            llm_factory=self._playbook_llm,
            run_kwargs={
                **common,
                "amount": amount,
                "days": delivery_days,
                "description": proposal.text,
                "valid_days": bid_cfg.get("valid_days"),
                "source_name": self.name,
                "project_id": str(project.external_id),
            },
            learn_kwargs=common,
        )
        if outcome.status is SubmissionStatus.SUBMITTED:
            self.note_proposal_sent()
            try:
                if self._route_store().mark_verified(self.name, owner_id=self._playbook_owner_id):
                    log.info("[ROUTE] source=%s verified by a confirmed proposal", self.name)
            except Exception:  # noqa: BLE001
                log.warning("[ROUTE] source=%s could not mark the route verified", self.name, exc_info=True)
        return outcome

    async def _auth_state(self, client: Any, page: Any, page_path: str, project: Project) -> dict[str, Any]:
        """Signed-in evidence for the project page; one reload before giving up.

        The saved cookies are already on this client, so a reload proves whether
        the guest view is a stale redirect or the real state of the session.
        """
        auth_cfg = self.settings.get("auth") or {}
        state = self.site_profile.session_state(page.text, auth_cfg)
        log.info(
            "[BID][AUTH] source=%s id=%s state=%s evidence=%r where=load",
            self.name,
            project.external_id,
            state.get("state"),
            state.get("evidence"),
        )
        require_web_session = bool(getattr(self.site_profile, "require_web_session_for_api_token", False))
        if state.get("state") != "logged_out" and not (
            require_web_session and state.get("state") == "unknown"
        ):
            return state
        try:
            page = await client.get(page_path)
            self._apply_js_cookies(client, page.text, str(page.url))
        except httpx.HTTPError as exc:
            log.warning(
                "[BID][AUTH] source=%s id=%s reload_failed=%s",
                self.name,
                project.external_id,
                type(exc).__name__,
            )
            return state
        reloaded = self.site_profile.session_state(page.text, auth_cfg)
        log.info(
            "[BID][AUTH] source=%s id=%s state=%s evidence=%r where=reload",
            self.name,
            project.external_id,
            reloaded.get("state"),
            reloaded.get("evidence"),
        )
        return reloaded

    async def _submit_bid_builtin(
        self,
        project: Project,
        proposal: Proposal,
        amount: int,
        delivery_days: int | None,
    ) -> SubmissionResult:
        if not self.credentials_present():
            await self.login()
        if not self.credentials_present():
            return self.fail(
                f"اعتبارنامه {self.name} تنظیم نشده است؛ در تلگرام «/market» را بزن "
                "و کوکی یا نام کاربری/رمز را وارد کن."
            )

        bid_cfg = self.settings.get("bid") or {}
        plan = self.proposal_plan(
            project, amount, delivery_days, getattr(proposal, "text", "") if proposal is not None else ""
        )
        detail_path = (self.settings.get("detail") or {}).get("path", "{external_id}")
        page_path = detail_path.format(external_id=project.external_id, url=project.url)

        client = await self.client()
        try:
            if bid_cfg.get("pre_submit_get"):
                await client.get(bid_cfg["pre_submit_get"])
            page = await client.get(page_path)
        except httpx.HTTPError as exc:
            return self.fail(f"خطای شبکه هنگام باز کردن صفحه پروژه: {exc}")

        # Keep the target URL query-free in logs; the HTML size and final path
        # are enough to diagnose an empty/changed form or a login/challenge page.
        log.debug(
            "[BID][PAGE-RESPONSE] source=%s id=%s status=%s final_url=%s html_chars=%s content_type=%r",
            self.name,
            project.external_id,
            page.status_code,
            str(page.url).split("?", 1)[0],
            len(page.text or ""),
            page.headers.get("content-type", ""),
        )

        if page.status_code in (301, 302, 401, 403) or "login" in str(page.url).lower():
            return self.fail("نشست منقضی شده است؛ در تلگرام «/market» کوکی را به‌روز کن.", page.status_code)
        if page.status_code >= 400:
            return self.fail(f"صفحه پروژه قابل دریافت نبود (HTTP {page.status_code}).", page.status_code)

        # Some sites gate POSTs on a trivial cookie their own JS sets
        # ("document.cookie = ...") and bounce everyone else to /login with
        # a «جاوا اسکریپت غیر فعال است» alert. Replaying those static
        # assignments is faithful browser behaviour, no JS engine needed.
        self._apply_js_cookies(client, page.text, str(page.url))

        # An awarded/closed project takes no new proposal. Stop here with the
        # site's own reason: a proposal for it would cost a full LLM call and a
        # browser attempt and could never be sent.
        availability = self.site_profile.proposal_state(
            page.text, {**(self.settings.get("detail") or {}), **bid_cfg}
        )
        if availability.get("available") is False:
            log.info(
                "[BID][PROJECT-CLOSED] source=%s id=%s state=%s evidence=%r",
                self.name,
                project.external_id,
                availability.get("state"),
                availability.get("evidence"),
            )
            return SubmissionResult(
                status=SubmissionStatus.SKIPPED,
                message=availability.get("reason") or "این پروژه پیشنهاد تازه نمی‌پذیرد.",
                payload_debug={
                    "project_closed": True,
                    "state": availability.get("state"),
                },
            )

        # A page can show the proposal trigger and still be the guest view: the
        # trigger exists logged out, the form never does. Ask the site for
        # signed-in evidence before hunting for a form that cannot be there.
        auth = await self._auth_state(client, page, page_path, project)
        require_web_session = bool(getattr(self.site_profile, "require_web_session_for_api_token", False))
        if require_web_session and auth.get("state") != "logged_in":
            state = str(auth.get("state") or "unknown")
            reason_code = "web_session_guest" if state == "logged_out" else "web_session_unproven"
            log.warning(
                "[BID][AUTH-FAILED] source=%s id=%s reason=%s evidence=%r",
                self.name,
                project.external_id,
                reason_code,
                auth.get("evidence"),
            )
            return SubmissionResult(
                status=SubmissionStatus.FAILED,
                message=(
                    f"اتصال مرورگری حساب «{self.name}» در صفحهٔ پیشنهاد تأیید نشد؛ "
                    "برای ایمنی هیچ پیشنهادی ثبت نشد. از /market دوباره وارد شو و /test را اجرا کن."
                ),
                payload_debug={
                    "reason_code": reason_code,
                    "auth_state": state,
                    "auth_evidence": auth.get("evidence"),
                    "path_problem": False,
                },
            )
        if auth.get("state") == "logged_out":
            log.warning(
                "[BID][AUTH-FAILED] source=%s id=%s reason=not_logged_in evidence=%r",
                self.name,
                project.external_id,
                auth.get("evidence"),
            )
            return SubmissionResult(
                status=SubmissionStatus.FAILED,
                message=(
                    "صفحه پروژه در حالت مهمان (بدون نشست) باز شد؛ فرم پیشنهاد فقط برای "
                    "کاربر واردشده باز می‌شود. یک‌بار در «/market» نشست این سایت را تازه کن "
                    "و با /test بررسی کن."
                ),
                payload_debug={
                    "reason_code": "not_logged_in",
                    "auth_state": "logged_out",
                    "auth_evidence": auth.get("evidence"),
                    "path_problem": False,
                },
            )

        # Functional evidence beats textual banners: many pages render a
        # "JavaScript را فعال کنید" notice server-side and hide it with JS.
        # If the real bid form is right there, the page is usable — only a
        # missing form + JS notice means the flow truly needs a browser.
        form_page_url = str(page.url)
        form, payload = parser.find_bid_form(page.text, bid_cfg, title_cleaner=self.site_profile.clean_title)
        if form is None:
            # The form often lives behind the «ارسال پیشنهاد» button (its own
            # page or an AJAX modal). Follow that URL once before diagnosing.
            followed = await self._follow_proposal_cta(client, page.text, form_page_url, bid_cfg, project)
            if followed is not None:
                form, payload, form_page_url = followed
        if form is None:
            # A login-gated CTA is more specific/actionable than a JS banner
            # (a logged-out page can show both), so it wins the diagnosis.
            login_link = parser.find_proposal_login_link(page.text, str(page.url))
            if login_link:
                log.warning(
                    "[BID][LOGIN-GATED] source=%s id=%s proposal_action_path=%s",
                    self.name,
                    project.external_id,
                    login_link,
                )
                return self.fail(
                    "لینک «ارسال پیشنهاد» در صفحه به مسیر ورود هدایت می‌شود؛ "
                    f"نشست فعلی «{self.name}» به‌عنوان واردشده تأیید نشد. "
                    "فقط نشست همین سایت را از /market دوباره متصل کن و با /test بررسی کن."
                )
            snippet = parser.javascript_requirement_snippet(page.text)
            if snippet:
                message = _javascript_required_message(snippet)
                log.warning(
                    "[BID][PAGE-RESPONSE] source=%s id=%s outcome=javascript_required notice=%r",
                    self.name,
                    project.external_id,
                    snippet,
                )
                return SubmissionResult(
                    status=SubmissionStatus.FAILED,
                    message=message,
                    http_status=page.status_code,
                    javascript_required=True,
                )
            # Next.js/React pages render the form only after the «ارسال پیشنهاد»
            # control opens a modal, so a static <form> search can never work.
            # Run the real click-and-fill flow in a browser instead.
            # A site whose proposal rules live in a ``proposal:`` block opens the
            # form only through the «ارسال پیشنهاد» click, even when an old saved
            # settings copy lost the ``modal_submit`` flag. Other sites keep the
            # old behaviour unless they opt in explicitly.
            needs_modal = bid_cfg.get("modal_submit") is not False and (
                bool(bid_cfg.get("modal_submit")) or bool(self.site_profile.modal_submit)
            )
            trigger = _trigger_label(self.site_profile, page.text)
            # The browser can only help when there is something to click (the
            # visible «ارسال پیشنهاد» trigger) or the page itself proved the
            # session. A profile that cannot read triggers never gates this.
            # A bare page with neither — an expired-session response, for
            # example — must get the diagnosis instead of a browser launch
            # that cannot open any modal and would mask the real reason
            # behind "browser unavailable".
            reads_triggers = callable(getattr(self.site_profile, "proposal_trigger_label", None))
            session_ok = auth.get("state") == "logged_in"
            if needs_modal and (session_ok or trigger or not reads_triggers):
                log.info(
                    "[BID][MODAL-FLOW] source=%s id=%s reason=no_static_form trigger=%r",
                    self.name,
                    project.external_id,
                    trigger,
                )
                return await submit_proposal_modal(
                    source_name=self.name,
                    page_url=form_page_url,
                    base_url=self.base_url,
                    cookies=client.cookies,
                    storage_state=self.browser_storage_state(),
                    browser_auth=self.browser_api_auth(),
                    project_id=str(project.external_id),
                    amount=amount,
                    days=delivery_days,
                    description=proposal.text,
                    user_agent=self.config.runtime.user_agent,
                    bid_cfg={**bid_cfg, "browser_debug": bid_cfg.get("browser_debug", _diagnostics_on())},
                    auth_cfg=self.settings.get("auth") or {},
                    dry_run=bool(bid_cfg.get("dry_run")),
                    featured=bool(plan.featured) if plan is not None else False,
                    milestones=bool(plan.milestones) if plan is not None else False,
                    form_spec=self.site_profile.form_dict(),
                    proposal_state=self.site_profile.proposal_state,
                    session_state=self.site_profile.session_state,
                    title_cleaner=self.site_profile.clean_title,
                )
            return self.fail(
                "صفحهٔ پروژه دریافت شد، اما فرم HTML ارسال پیشنهاد شناسایی نشد؛ "
                "جزئیات فرم و لینک‌های ارسال در لاگ [BID][FORM-NOT-FOUND] ثبت شده‌اند."
            )

        mapping = parser.map_bid_fields(form, bid_cfg)
        if "description" not in mapping:
            return self.fail("فیلد متن پیشنهاد در فرم شناسایی نشد.")

        payload[mapping["description"]] = proposal.text
        if "amount" in mapping:
            payload[mapping["amount"]] = str(int(amount))
        if delivery_days and "days" in mapping:
            payload[mapping["days"]] = str(delivery_days)

        # Some sites render a JS/AJAX bid form whose real endpoint is attached
        # to the submit button (e.g. data-href), not to the <form>. Do not
        # silently POST proposal data to the project URL in that situation:
        # HTTP 200 from the project page is not evidence that a bid was saved.
        raw_action = str(form.get("action") or form.get("data-action") or form.get("data-url") or "")
        if not raw_action:
            submitter = form.select_one(
                "button[data-href], input[data-href], button[data-url], input[data-url], "
                "button[data-action], input[data-action]"
            )
            if submitter is not None:
                endpoint_attr = next(
                    (name for name in ("data-href", "data-url", "data-action") if submitter.get(name)),
                    "",
                )
                submitter_action = str(submitter.get(endpoint_attr) or "").strip() if endpoint_attr else ""
                if submitter_action:
                    endpoint = urljoin(form_page_url, submitter_action)
                    endpoint_path = urlsplit(endpoint).path
                    form_id = str(form.get("id") or "")
                    form_name = str(form.get("name") or "")
                    submitter_id = str(submitter.get("id") or "")
                    field_names = sorted(str(name) for name in payload)
                    if bool(bid_cfg.get("browser_submit")):
                        log.info(
                            "[BID][BROWSER-SUBMIT-START] source=%s id=%s endpoint_path=%s "
                            "form_id=%r submitter_id=%r fields=%r",
                            self.name,
                            project.external_id,
                            endpoint_path,
                            form_id,
                            submitter_id,
                            field_names,
                        )
                        return await submit_js_managed_form(
                            source_name=self.name,
                            base_url=self.base_url,
                            page_url=form_page_url,
                            project_id=str(project.external_id),
                            user_agent=self.config.runtime.user_agent,
                            cookies=client.cookies,
                            storage_state=self.browser_storage_state(),
                            browser_auth=self.browser_api_auth(),
                            form_id=form_id,
                            form_name=form_name,
                            submitter_id=submitter_id,
                            endpoint_attribute=endpoint_attr,
                            endpoint_url=endpoint,
                            field_mapping=mapping,
                            proposal_text=proposal.text,
                            amount=amount,
                            delivery_days=delivery_days,
                            bid_cfg={
                                **bid_cfg,
                                "browser_debug": bid_cfg.get("browser_debug", _diagnostics_on()),
                            },
                            auth_cfg=self.settings.get("auth") or {},
                        )
                    message = (
                        "فرم ارسال پیشنهاد action معمولی ندارد و مسیر ارسال روی دکمه‌ی submit "
                        "به‌صورت data-href/data-url/data-action تعریف شده است؛ این نشانه‌ی فرم "
                        "وابسته به JavaScript/AJAX است. برای جلوگیری از ارسال اشتباه، BidPilot "
                        "درخواست POST به URL صفحه پروژه نفرستاد. ثبت پیشنهاد انجام نشده است؛ "
                        "این فرم باید با گردش کار مرورگریِ مجاز و مطابق قوانین سایت بررسی شود."
                    )
                    log.warning(
                        "[BID][JS-AJAX-FORM-DETECTED] source=%s id=%s form_id=%r form_name=%r "
                        "form_action_present=False form_method_attr=%r submitter_id=%r "
                        "submitter_tag=%s endpoint_attribute=%s endpoint_path=%s fields=%r "
                        "has_csrf_field=%s has_key_field=%s decision=abort_without_request",
                        self.name,
                        project.external_id,
                        form_id,
                        form_name,
                        str(form.get("method") or ""),
                        submitter_id,
                        submitter.name,
                        endpoint_attr,
                        endpoint_path,
                        field_names,
                        any(name.casefold() in {"_token", "_csrf", "csrf_token"} for name in field_names),
                        any(name.casefold() == "key" for name in field_names),
                    )
                    log.error(
                        "[BID][SUBMIT-ABORT] source=%s id=%s reason=js_managed_form_no_native_action "
                        "page_path=%s submitter_endpoint_path=%s no_request_sent=true",
                        self.name,
                        project.external_id,
                        urlsplit(form_page_url).path,
                        endpoint_path,
                    )
                    return SubmissionResult(
                        status=SubmissionStatus.FAILED,
                        message=message,
                        http_status=page.status_code,
                        payload_debug={
                            "action_source": "submitter_data_attribute",
                            "endpoint_path": endpoint_path,
                            "form_id": form_id,
                            "submitter_id": submitter_id,
                            "fields": field_names,
                            "request_sent": False,
                        },
                        javascript_required=True,
                    )

        # For native HTML forms, an explicit form action is preferred. Keep the
        # legacy current-page fallback only when the page has no JS submitter
        # endpoint; the diagnostic above catches the known AJAX shape safely.
        action_source = "action" if form.get("action") else ("data-attr" if raw_action else "page-url")
        action = urljoin(form_page_url, raw_action or form_page_url)
        method = (form.get("method") or "post").upper()
        log.info(
            "[BID][SUBMIT-REQUEST] source=%s id=%s method=%s action_path=%s action_source=%s "
            "fields=%r referer_path=%s",
            self.name,
            project.external_id,
            method,
            urlsplit(action).path,
            action_source,
            sorted(payload),
            urlsplit(form_page_url).path,
        )

        submit_headers = {
            "Referer": form_page_url,
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
        }
        if payload.get("_token"):
            submit_headers["X-CSRF-TOKEN"] = str(payload["_token"])
        if isinstance(bid_cfg.get("headers"), dict):
            submit_headers.update({str(k): str(v) for k, v in bid_cfg["headers"].items()})

        try:
            if method == "POST":
                response = await client.post(action, data=payload, headers=submit_headers)
            else:
                response = await client.get(action, params=payload, headers=submit_headers)
        except httpx.HTTPError as exc:
            return self.fail(f"خطای شبکه هنگام ارسال پیشنهاد: {exc}")

        final_path = urlsplit(str(response.url)).path
        location = str(response.headers.get("location") or "")
        location_path = urlsplit(urljoin(str(response.url), location)).path if location else ""
        redirect_history = [
            {"status": item.status_code, "path": urlsplit(str(item.url)).path}
            for item in response.history[:6]
        ]
        login_path_re = re.compile(r"/(?:login|signin|sign-in|auth/login)(?:/|$)", re.I)
        redirected_paths = [final_path, location_path, *(item["path"] for item in redirect_history)]
        notices = parser.extract_response_notices(response.text) + parser.extract_json_notices(response.text)
        # Diagnosis order matters (this exact response shape occurred in
        # production): POST -> 302 -> /login page whose visible alert says
        # «جاوا اسکریپت غیر فعال است». The old order called that "session
        # expired", hard-stopped the scheduler and sent the user on a futile
        # cookie-refresh loop while the cookie was perfectly valid. So:
        #   1) an explicit success confirmation outranks everything;
        #   2) an explicit visible JavaScript alert outranks a login redirect
        #      (the site is telling us the *reason* for the bounce);
        #   3) only then does a bare login redirect mean "session expired".
        # Subscription / daily-limit is terminal and outranks JS/login diagnosis
        if parser.requires_subscription(response.text):
            sub_msg = parser.subscription_limit_snippet(response.text)
            daily = parser.is_daily_limit_error(response.text)
            if daily:
                message = (
                    f"⛔ سقف ارسال روزانه پر شده است ({sub_msg[:120]}). "
                    "حساب رایگان پارس‌کدرز روزی ۱ پیشنهاد اجازه می‌دهد. "
                    "برای ادامه، اشتراک تهیه کنید. جست‌وجو متوقف شد."
                )
            else:
                message = (
                    f"⛔ اشتراک حساب پارس‌کدرز به پایان رسیده ({sub_msg[:120]}). "
                    "برای ارسال پیشنهاد بیشتر باید اشتراک را تمدید کنید. جست‌وجو متوقف شد."
                )
            log.warning(
                "[BID][SUBMIT-RESPONSE] source=%s id=%s outcome=subscription_required daily=%s snippet=%r",
                self.name,
                project.external_id,
                daily,
                sub_msg,
            )
            return SubmissionResult(
                status=SubmissionStatus.FAILED,
                message=message,
                http_status=response.status_code,
                subscription_required=True,
                payload_debug={
                    "action": action,
                    "fields": sorted(payload),
                    "limit": "daily" if daily else "subscription",
                },
            )

        _ok_preview, _ = parser.detect_success(response.status_code, response.text, bid_cfg)
        js_notice = next((item for item in notices if parser.requires_javascript(item)), "")
        if not _ok_preview and js_notice:
            message = _javascript_required_message(js_notice)
            log.warning(
                "[BID][SUBMIT-RESPONSE] source=%s id=%s status=%s action_path=%s final_path=%s "
                "location_path=%s redirects=%r response_chars=%s notices=%r "
                "outcome=javascript_required message=%r",
                self.name,
                project.external_id,
                response.status_code,
                urlsplit(action).path,
                final_path,
                location_path,
                redirect_history,
                len(response.text or ""),
                notices,
                message,
            )
            return SubmissionResult(
                status=SubmissionStatus.FAILED,
                message=message,
                http_status=response.status_code,
                payload_debug={"action": action, "fields": sorted(payload)},
                javascript_required=True,
            )

        if any(login_path_re.search(path) for path in redirected_paths if path):
            message = (
                "نشست منقضی شده است؛ ارسال متوقف شد. از /market ورود/کوکی را به‌روز کن و با /test بررسی کن."
            )
            log.warning(
                "[BID][SUBMIT-RESPONSE] source=%s id=%s status=%s action_path=%s final_path=%s "
                "location_path=%s redirects=%r response_chars=%s notices=%r outcome=auth_required",
                self.name,
                project.external_id,
                response.status_code,
                urlsplit(action).path,
                final_path,
                location_path,
                redirect_history,
                len(response.text or ""),
                notices,
            )
            return self.fail(message, response.status_code)

        # (Success was already ruled in/out above via _ok_preview; a
        # whole-page JS banner with no alert notice is the last JS signal.)
        if not _ok_preview and parser.requires_javascript(response.text):
            notice = next((item for item in notices if parser.requires_javascript(item)), "")
            message = _javascript_required_message(notice)
            log.warning(
                "[BID][SUBMIT-RESPONSE] source=%s id=%s status=%s method=%s action_path=%s "
                "final_path=%s location_path=%s redirects=%r content_type=%r response_chars=%s "
                "notices=%r outcome=javascript_required message=%r",
                self.name,
                project.external_id,
                response.status_code,
                method,
                urlsplit(action).path,
                final_path,
                location_path,
                redirect_history,
                response.headers.get("content-type", ""),
                len(response.text or ""),
                notices,
                message,
            )
            return SubmissionResult(
                status=SubmissionStatus.FAILED,
                message=message,
                http_status=response.status_code,
                payload_debug={"action": action, "fields": sorted(payload)},
                javascript_required=True,
            )

        ok, message = parser.detect_success(response.status_code, response.text, bid_cfg)
        log_method = log.info if ok else log.warning
        log_method(
            "[BID][SUBMIT-RESPONSE] source=%s id=%s status=%s method=%s action_path=%s "
            "final_path=%s location_path=%s redirects=%r content_type=%r response_chars=%s "
            "notices=%r outcome=%s message=%r",
            self.name,
            project.external_id,
            response.status_code,
            method,
            urlsplit(action).path,
            final_path,
            location_path,
            redirect_history,
            response.headers.get("content-type", ""),
            len(response.text or ""),
            notices,
            "confirmed_success" if ok else "not_confirmed",
            message,
        )
        # An arbitrary redirect is not proof that the proposal was registered.
        return SubmissionResult(
            status=SubmissionStatus.SUBMITTED if ok else SubmissionStatus.FAILED,
            message=message,
            http_status=response.status_code,
            payload_debug={"action": action, "fields": sorted(payload)},
        )

    async def aclose(self) -> None:  # type: ignore[override]
        for client in self._llm_clients:
            try:
                await client.aclose()
            except Exception:  # pragma: no cover - closing must never raise
                pass
        self._llm_clients.clear()
        self._persist_refreshed_session()
        await super().aclose()

    def _persist_refreshed_session(self) -> None:
        """Write session cookies the site rotated during this run back to the user's vault.

        Runs only after the session was proven by the site's own logged-in markers,
        for the user's own verified cookie session, and never raises.
        """
        if not getattr(self, "_session_proven", False) or self._client is None:
            return
        if getattr(self.credentials, "method", "") != "cookie":
            return
        try:
            from ..credentials import merge_refreshed_session_cookies, site_credentials
            from ..settings_store import get_store

            chat_id = getattr(self, "_credential_chat_id", None)
            store = get_store()
            # /market marks the account verified after verify_session returns. Re-read
            # the vault here instead of trusting this source's stale dataclass copy.
            current = site_credentials(
                self.name,
                store,
                chat_id=chat_id,
                method_default=str((self.settings.get("auth") or {}).get("mode") or "cookie"),
            )
            if current.method != "cookie" or not current.verified:
                return
            host = (urlsplit(self.base_url).hostname or "").casefold()
            if not host:
                return
            refreshed: dict[str, str] = {}
            for cookie in list(self._client.cookies.jar):
                domain = str(getattr(cookie, "domain", "") or "").casefold().lstrip(".")
                if not domain or not (host == domain or host.endswith("." + domain)):
                    continue  # never take another domain's cookie into this account
                if getattr(cookie, "value", None):
                    refreshed[str(cookie.name)] = str(cookie.value)
            if not refreshed:
                return
            if merge_refreshed_session_cookies(store, self.name, refreshed, chat_id=chat_id):
                log.info("%s: refreshed session cookie saved (encrypted)", self.name)
        except Exception as exc:  # noqa: BLE001 - closing the client must never raise
            log.debug("%s: session refresh not saved (%s)", self.name, type(exc).__name__)


def _hidden_inputs(html: str) -> dict[str, str]:
    soup = BeautifulSoup(html, "lxml")
    values: dict[str, str] = {}
    for node in soup.select("input[type=hidden][name]"):
        name = node.get("name")
        if name:
            values[str(name)] = str(node.get("value") or "")
    return values


def _looks_like_login_page(html: str, auth: dict[str, Any]) -> bool:
    markers = auth.get("failure_text_contains") or ["رمز عبور", "کپچا", "captcha", "ورود ناموفق"]
    lowered = (html or "").lower()
    return any(str(marker).lower() in lowered for marker in markers) and (
        auth.get("password_field", "password") in (html or "")
    )


__all__ = ["HtmlMarketSource", "load_yaml_settings", "merge_settings"]
