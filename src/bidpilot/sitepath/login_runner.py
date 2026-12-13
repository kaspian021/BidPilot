"""Perform an interactive login in a real browser with user-supplied values.

The adaptive flow detects the current screen locally and keeps one browser context
open across phases (for example phone number -> password -> SMS code). Selectors
and input values remain in that session; values are never logged or persisted as
shared site metadata. A resulting first-party cookie header is saved only to the
user's own encrypted credentials after the marketplace adapter verifies it.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sys
import time
import traceback
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

from .. import obs
from ..logging_utils import scrub_sensitive
from ..sources import browser_submit as bs
from . import login_learner as ll
from .login_catalog import LoginMethodCatalog
from .login_schema import LoginInput, LoginPath

log = logging.getLogger(__name__)

_SETTLE_S = 12.0
_LOGIN_CLICK_TIMEOUT_MS = 10_000
_NEXT_PHASE_PROBE_INTERVAL_S = 2.0
_AUTH_REJECTION_PATTERNS = (
    r"(?:رمز|گذرواژه).{0,35}(?:اشتباه|نادرست|نامعتبر)",
    r"(?:اشتباه|نادرست|نامعتبر).{0,35}(?:رمز|گذرواژه)",
    r"(?:نام\s*کاربری|ایمیل|شماره\s*(?:موبایل|تلفن)).{0,40}(?:اشتباه|نادرست|نامعتبر|وجود\s*ندارد|یافت\s*نشد)",
    r"(?:اطلاعات|مشخصات|اعتبارنامه).{0,30}ورود.{0,30}(?:اشتباه|نادرست|نامعتبر)",
    r"(?:کد|رمز\s*یک\s*بارمصرف|رمز\s*یکبارمصرف).{0,30}(?:اشتباه|نادرست|نامعتبر|منقضی)",
    r"(?:اشتباه|نادرست|نامعتبر|منقضی).{0,30}(?:کد|رمز\s*یک\s*بارمصرف|رمز\s*یکبارمصرف)",
    r"(?:رمز|گذرواژه|نام\s*کاربری|ایمیل|شماره\s*(?:موبایل|تلفن)|اطلاعات\s*ورود|کد).{0,40}(?:wrong|incorrect|invalid|expired)",
    r"(?:wrong|incorrect|invalid|expired).{0,40}(?:password|credential|username|email|phone|code|otp)",
    r"(?:user|account).{0,40}(?:not found|does not exist|not exist)",
    r"(?:password|credential|username|email|phone|code|otp).{0,40}(?:wrong|incorrect|invalid|expired)",
)


def _is_explicit_auth_rejection(notice: str) -> bool:
    """Only treat an unambiguous credential/code rejection as bad_login."""
    folded = " ".join(str(notice or "").casefold().replace("ي", "ی").replace("ك", "ک").split())
    return any(re.search(pattern, folded, re.IGNORECASE) for pattern in _AUTH_REJECTION_PATTERNS)


def _is_auth_diagnostic_url(url: str) -> bool:
    """Identify likely authentication endpoints without retaining URL query data."""
    try:
        parsed = urlsplit(str(url or ""))
    except ValueError:
        return False
    return bool(
        re.search(
            r"(?:^|[.-])(?:accounts?|identity|auth|sso|login)(?:[.-]|$)",
            parsed.hostname or "",
            re.IGNORECASE,
        )
        or re.search(
            r"/(?:auth|oauth2?|sso|login|log-in|signin|sign-in|token|session|identity|verify|verification|otp)(?:/|$)",
            parsed.path,
            re.IGNORECASE,
        )
    )


_RECAPTCHA_EXTERNAL_PATHS = {
    # Google's public reCAPTCHA loader and its same-service challenge endpoints.
    "www.google.com": ("/recaptcha/api.js", "/recaptcha/api2/"),
    # Google's regional/privacy-hosted reCAPTCHA deployment uses the same paths.
    "www.recaptcha.net": ("/recaptcha/api.js", "/recaptcha/api2/"),
    # Versioned scripts/styles and challenge images served by the official CAPTCHA.
    "www.gstatic.com": ("/recaptcha/releases/", "/recaptcha/api2/"),
    # reCAPTCHA's visible challenge uses the Roboto font from Google's font CDN.
    "fonts.gstatic.com": ("/s/roboto/",),
}
# The gstatic challenge runtime may be classified by Chromium as "other" (for
# example, when a script is loaded through a worker/importScripts request).
_RECAPTCHA_RESOURCE_TYPES = {"document", "script", "stylesheet", "image", "font", "xhr", "fetch", "other"}


def _is_allowed_recaptcha_resource(url: str, resource_type: str) -> bool:
    """Allow only the documented Google reCAPTCHA loader/challenge assets.

    This does not bypass the challenge or trust third-party identity providers.
    It merely lets the site's own CAPTCHA dependency load so the site can enforce
    its normal human-verification flow.
    """
    if resource_type not in _RECAPTCHA_RESOURCE_TYPES:
        return False
    try:
        parsed = urlsplit(str(url or ""))
        if parsed.scheme != "https":
            return False
        host = (parsed.hostname or "").casefold()
        path = parsed.path.casefold()
    except ValueError:
        return False
    prefixes = _RECAPTCHA_EXTERNAL_PATHS.get(host, ())
    if host == "fonts.gstatic.com" and resource_type != "font":
        return False
    return any(path.startswith(prefix) if prefix.endswith("/") else path == prefix for prefix in prefixes)


def _bare(host: str) -> str:
    host = (host or "").casefold()
    return host[4:] if host.startswith("www.") else host


def same_site(url_a: str, url_b: str) -> bool:
    """Same HTTPS site: the configured host and its subdomains, with www normalized."""
    try:
        a, b = urlsplit(url_a), urlsplit(url_b)
        if a.username or a.password or b.username or b.password:
            return False
        a_port = a.port or (443 if a.scheme == "https" else 80 if a.scheme == "http" else None)
        b_port = b.port or (443 if b.scheme == "https" else 80 if b.scheme == "http" else None)
        a_host, b_host = _bare(a.hostname or ""), _bare(b.hostname or "")
        # A marketplace may submit credentials to its own API subdomain (for example,
        # api.example.com). Trust only the configured host and dot-delimited children;
        # unrelated domains and lookalike suffixes remain outside the boundary.
        same_site_host = bool(a_host and b_host) and (a_host == b_host or a_host.endswith("." + b_host))
        if a.scheme == b.scheme == "https":
            return same_site_host and a_port == b_port == 443
        # Plain HTTP is permitted only for an explicit loopback test server.
        loopback = {"localhost", "127.0.0.1", "::1"}
        return a.scheme == b.scheme == "http" and a_host == b_host and a_host in loopback and a_port == b_port
    except ValueError:
        return False


def _cookie_matches(domain: str, host: str) -> bool:
    """Accept host-only or parent-domain cookies, never child-subdomain cookies."""
    d, h = _bare(domain.lstrip(".")), _bare(host)
    return bool(d) and (d == h or h.endswith("." + d))


_NON_AUTH_COOKIE_NAME = re.compile(
    r"(?:csrf|xsrf|analytics|^_ga(?:$|_)|^_gid$|^_fbp$|"
    r"consent|preference|locale|language|theme|cookie.?notice|tracking)",
    re.IGNORECASE,
)


def _is_auth_cookie(cookie: dict[str, Any], host: str) -> bool:
    name = str(cookie.get("name") or "").strip()
    value = str(cookie.get("value") or "")
    return bool(
        name
        and not _NON_AUTH_COOKIE_NAME.search(name)
        and _cookie_matches(str(cookie.get("domain") or ""), host)
        and re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
        and not any(char in value for char in ("\r", "\n", ";"))
    )


_DIGITS = re.compile(r"^[\d۰-۹٠-٩+\s\-]+$")
_DIGIT_TRANSLATION = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_INVISIBLE_CHARS = dict.fromkeys(map(ord, "​‌‍‎‏‪‫‬⁠﻿"))


def normalize_login_value(kind: str, value: str) -> str:
    """Make a typed identifier/OTP match what the site's own form expects.

    Users type Persian/Arabic digits, spaces, dashes or zero-width characters
    (common when copying an SMS code). Sites compare plain ASCII, so a mistyped
    *format* would otherwise look like a wrong phone number or code. Passwords
    and any non-numeric value are returned untouched.
    """
    text = str(value)
    if kind not in {"identifier", "otp"}:
        return text
    cleaned = text.translate(_INVISIBLE_CHARS).strip()
    if not cleaned or not _DIGITS.fullmatch(cleaned):
        return text  # an e-mail / username / mixed value: never rewrite it
    return re.sub(r"[\s\-]+", "", cleaned.translate(_DIGIT_TRANSLATION))


def value_shape(value: str) -> dict[str, Any]:
    """Describe a typed value for diagnostics without ever exposing its content."""
    text = str(value)
    return {
        "length": len(text),
        "digits_only": text.isdigit(),
        "has_plus": text.startswith("+"),
    }


# Visible, human-readable validation messages a site shows next to a rejected field.
_VALIDATION_SCRIPT = """
() => {
  const visible = (el) => {
    if (!el) return false;
    const rect = el.getBoundingClientRect();
    const style = getComputedStyle(el);
    return rect.width > 0 && rect.height > 0
      && style.display !== 'none' && style.visibility !== 'hidden';
  };
  const found = [];
  const add = (el) => {
    if (!el || !visible(el)) return;
    const text = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
    if (text && text.length <= 200 && !found.includes(text)) found.push(text);
  };
  document.querySelectorAll('[role="alert"],[aria-live="assertive"],[aria-live="polite"]').forEach(add);
  document.querySelectorAll('[aria-invalid="true"]').forEach((input) => {
    String(input.getAttribute('aria-describedby') || '').split(/\\s+/).filter(Boolean)
      .forEach((id) => add(document.getElementById(id)));
    add(input.parentElement && input.parentElement.querySelector(
      '[class*="error" i],[class*="invalid" i],[class*="helper" i],[class*="hint" i]'));
  });
  document.querySelectorAll(
    'form [class*="error" i],form [class*="invalid" i],form [class*="helper" i]'
  ).forEach(add);
  return found.slice(0, 4);
}
"""


def _input_shape_hint(shapes: dict[str, dict[str, Any]]) -> str:
    """A format hint for the most common mistake: an Iranian mobile typed without its leading zero."""
    identifier = shapes.get("identifier") or {}
    if identifier.get("digits_only") and identifier.get("length") == 10:
        return "شمارهٔ واردشده ۱۰ رقم است؛ شمارهٔ موبایل معمولاً ۱۱ رقم و با 09 شروع می‌شود (صفر اولش را فراموش نکن)."
    if identifier.get("digits_only") and identifier.get("length") not in (None, 0):
        return f"مقدار واردشده {identifier['length']} رقم است؛ قالب موردنظر سایت را بررسی کن."
    return ""


def sanitize_validation_text(text: str) -> str:
    """Keep a site's validation text useful but never echo digits the user typed."""
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    cleaned = re.sub(r"\d{6,}", "•••", cleaned.translate(_DIGIT_TRANSLATION))
    return scrub_sensitive(cleaned)[:160]


@dataclass
class LoginOutcome:
    #: need_input | ok | bad_login | invalid_input | captcha | structural | transient | failed
    status: str
    message: str = ""
    inputs: list[LoginInput] = field(default_factory=list)
    cookie_header: str = ""
    #: Bearer token the site's own browser used (empty when the site has none)
    api_token: str = ""
    #: the token's own `exp`, epoch seconds (0 = unknown)
    api_token_expires_at: int = 0
    #: The (possibly completed) path — save it only after status == "ok".
    path: LoginPath | None = None
    user_note: str = ""
    options: list[Any] = field(default_factory=list)
    catalog: LoginMethodCatalog | None = None


class LoginSession:
    def __init__(
        self,
        *,
        site: str,
        base_url: str,
        login_url: str | None = None,
        path: LoginPath | None = None,
        llm: Any | None = None,
        user_agent: str = "",
        timeout_s: float = 900.0,
        hint: str = "",
        catalog_mode: bool = False,
        catalog: LoginMethodCatalog | None = None,
        method_routes: dict[str, tuple[int, LoginPath]] | None = None,
    ) -> None:
        self.site, self.base_url, self.path, self.llm = site, base_url, path, llm
        self.trace_id = obs.new_id("lg-")
        #: Bearer token seen on the site's own API requests (never logged)
        self._api_token = ""
        self._api_token_claims: Any | None = None
        self._session_started_monotonic = time.monotonic()
        self._submit_id = ""
        self._submit_started_monotonic: float | None = None
        self._request_started_monotonic: dict[int, float] = {}
        self._last_auth_evidence_signature = ""
        self._last_auth_evidence_reason = "not_checked"
        self.catalog_mode = bool(catalog_mode)
        self.catalog = catalog
        self.method_routes = dict(method_routes or {})
        self.selected_method_id = ""
        self.selected_version: int | None = None
        self.login_url = login_url or (urljoin(base_url, path.login_path) if path else base_url)
        self.user_agent, self.hint = user_agent, hint
        self.timeout_s = max(1.0, float(timeout_s))
        self.deadline = time.monotonic() + self.timeout_s
        self.phase = 0
        self.learned_live = False
        self._pw: Any = None
        self._browser: Any = None
        self._page: Any = None
        self._external_request_blocked = False
        self._submit_request_count = 0
        self._submit_request_method = ""
        self._submit_request_path = ""
        self._last_input_shapes: dict[str, dict[str, Any]] = {}
        self._submit_navigation_seen = False
        self._last_next_phase_probe_elapsed = float("-inf")
        self._same_form_after_submit_logged = False
        # During initial page load, third-party analytics/iframes are blocked but
        # must not be mistaken for an external identity provider. We only watch
        # for external auth traffic while the user is actually submitting a form.
        self._monitor_external_auth = False
        #: values typed by the user for the current screen; they may never appear in a URL
        self._secrets: list[str] = []
        self._secret_in_url = False
        # Compare the real first-party cookie jar before/after authentication. Cookie
        # names are site-defined and must not be used as an auth-classification rule.
        self._initial_cookie_snapshot: dict[tuple[str, str, str], str] = {}
        # A separate baseline is captured immediately before each submit phase so
        # a pre-auth cookie issued during an earlier OTP step cannot prove this one.
        self._submit_cookie_snapshot: dict[tuple[str, str, str], str] | None = None

    @staticmethod
    def _url_location(url: str) -> tuple[str, str]:
        """Return only a redacted host/path; never include query, fragment or path tokens."""
        try:
            parsed = urlsplit(str(url or ""))
            path = scrub_sensitive(parsed.path or "/")
            path = re.sub(r"/[A-Za-z0-9._~-]{32,}(?=/|$)", "/<redacted>", path)
            return parsed.hostname or "", path
        except ValueError:
            return "", ""

    def _event(self, name: str, level: int = logging.INFO, **fields: Any) -> None:
        """Emit trace-correlated events with the exact Python call site."""
        fields.setdefault("site", self.site)
        trace_id = getattr(self, "trace_id", None)
        if not trace_id:
            trace_id = obs.new_id("lg-")
            self.trace_id = trace_id
        fields.setdefault("trace_id", trace_id)
        submit_id = getattr(self, "_submit_id", "")
        if submit_id:
            fields.setdefault("submit_id", submit_id)
        try:
            caller = sys._getframe(1)
            fields.setdefault("source_file", __file__.rsplit("/", 1)[-1].rsplit("\\", 1)[-1])
            fields.setdefault("source_function", caller.f_code.co_name)
            fields.setdefault("source_line", caller.f_lineno)
        except (AttributeError, ValueError):
            pass
        obs.event(name, level, **fields)

    @staticmethod
    def _exception_fields(exc: BaseException) -> dict[str, Any]:
        """Safe exception location data; never records exception messages."""
        frames = traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []
        tail = frames[-5:]
        last = tail[-1] if tail else None
        return {
            "error_type": type(exc).__name__,
            "error_file": last.filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1] if last else "",
            "error_function": last.name if last else "",
            "error_line": last.lineno if last else 0,
            "error_frames": [f"{frame.name}:{frame.lineno}" for frame in tail],
        }

    def _auth_evidence(self, reason_code: str, **fields: Any) -> None:
        signature = repr((reason_code, sorted(fields.items())))
        self._last_auth_evidence_reason = reason_code
        if signature == self._last_auth_evidence_signature:
            return
        self._last_auth_evidence_signature = signature
        self._event("login_auth_evidence_probe", logging.INFO, reason_code=reason_code, **fields)

    def _attach_browser_diagnostics(self) -> None:
        """Attach metadata-only Playwright listeners; never log console text, headers or bodies."""
        if self._page is None:
            return

        def on_console(message: Any) -> None:
            try:
                kind = str(getattr(message, "type", "") or "")
                if kind not in {"error", "warning"}:
                    return
                location = getattr(message, "location", {}) or {}
                raw_url = str(location.get("url", "") or "")
                if urlsplit(raw_url).path.rstrip("/") == "/notification/get-notification-data":
                    return
                host, path = self._url_location(raw_url)
                first_party = bool(raw_url) and same_site(raw_url, self.base_url)
                self._event(
                    "login_browser_console",
                    # a blocked analytics/chat/captcha script is expected noise: only
                    # the site's own errors may hide a real problem
                    logging.WARNING if (kind == "error" and first_party) else logging.INFO,
                    site=self.site,
                    console_type=kind,
                    host=host,
                    path=path,
                    line=int(location.get("lineNumber") or 0),
                    column=int(location.get("columnNumber") or 0),
                )
            except Exception:  # noqa: BLE001 - diagnostics must never affect login
                pass

        def on_page_error(error: Exception) -> None:
            try:
                host, path = self._url_location(str(getattr(self._page, "url", "") or ""))
                self._event(
                    "login_browser_page_error",
                    logging.WARNING,
                    site=self.site,
                    error_type=type(error).__name__,
                    host=host,
                    path=path,
                )
            except Exception:  # noqa: BLE001
                pass

        def on_request(request: Any) -> None:
            """Record first-party traffic caused by an explicit submit, without payloads."""
            if not self._monitor_external_auth:
                return
            try:
                request_url = str(getattr(request, "url", "") or "")
                if not same_site(request_url, self.base_url):
                    return
                method = str(getattr(request, "method", "") or "").upper()
                resource_type = str(getattr(request, "resource_type", "") or "")
                self._request_started_monotonic[id(request)] = time.monotonic()
                is_navigation = False
                try:
                    is_navigation = bool(request.is_navigation_request()) and (
                        self._page is not None and request.frame == self._page.main_frame
                    )
                except Exception:  # noqa: BLE001 - detached frames are not main navigation
                    pass
                if method in {"GET", "HEAD"} and not is_navigation:
                    return
                host, path = self._url_location(request_url)
                self._submit_request_count += 1
                self._submit_request_method = method
                self._submit_request_path = path
                self._submit_navigation_seen = self._submit_navigation_seen or is_navigation
                self._event(
                    "login_browser_submit_request",
                    logging.INFO,
                    site=self.site,
                    host=host,
                    path=path,
                    method=method,
                    resource_type=resource_type,
                    main_frame_navigation=is_navigation,
                    phase=self.phase,
                )
            except Exception:  # noqa: BLE001 - diagnostics must never affect login
                pass

        def on_request_failed(request: Any) -> None:
            try:
                resource_type = str(getattr(request, "resource_type", "") or "")
                if resource_type not in {"document", "script", "stylesheet", "xhr", "fetch"}:
                    return
                request_url = str(getattr(request, "url", "") or "")
                host, path = self._url_location(request_url)
                is_same_site = same_site(request_url, self.base_url)
                parsed = urlsplit(request_url)
                external_auth_candidate = bool(
                    re.search(
                        r"(?:^|[.-])(?:accounts?|identity|auth|sso|login)(?:[.-]|$)",
                        parsed.hostname or "",
                        re.IGNORECASE,
                    )
                    or re.search(
                        r"/(?:auth|oauth2?|sso|login|log-in|signin|sign-in|token|session|identity|verify|verification|otp)(?:/|$)",
                        parsed.path,
                        re.IGNORECASE,
                    )
                )
                request_started = self._request_started_monotonic.pop(id(request), None)
                failure_text = str(getattr(request, "failure", "") or "")
                failure_match = re.search(r"(?:net::|NS_ERROR_)[A-Z0-9_]+", failure_text)
                failure_code = failure_match.group(0) if failure_match else "unclassified"
                expected_failure = (not is_same_site) or failure_code == "net::ERR_ABORTED"
                self._event(
                    "login_browser_request_failed",
                    logging.INFO if expected_failure else logging.WARNING,
                    host=host,
                    path=path,
                    method=str(getattr(request, "method", "") or ""),
                    resource_type=resource_type,
                    same_site=is_same_site,
                    external_auth_candidate=external_auth_candidate,
                    monitor_external_auth=self._monitor_external_auth,
                    failure_code=failure_code,
                    expected_failure=expected_failure,
                    request_elapsed_ms=(
                        int((time.monotonic() - request_started) * 1000)
                        if request_started is not None
                        else None
                    ),
                )
            except Exception:  # noqa: BLE001
                pass

        def on_response(response: Any) -> None:
            try:
                status = int(getattr(response, "status", 0) or 0)
                request = getattr(response, "request", None)
                resource_type = str(getattr(request, "resource_type", "") or "")
                if resource_type not in {"document", "script", "xhr", "fetch"}:
                    return
                response_url = str(getattr(response, "url", "") or "")
                method = str(getattr(request, "method", "") or "").upper()
                host, path = self._url_location(response_url)
                is_same_site = same_site(response_url, self.base_url)
                is_recaptcha = (
                    host in {"www.google.com", "www.recaptcha.net", "www.gstatic.com"}
                    and "/recaptcha/" in path
                )
                request_started = self._request_started_monotonic.pop(id(request), None)
                request_elapsed_ms = (
                    int((time.monotonic() - request_started) * 1000) if request_started is not None else None
                )
                related = (
                    self._monitor_external_auth
                    and (is_same_site or is_recaptcha)
                    and (method not in {"GET", "HEAD"} or resource_type == "document" or is_recaptcha)
                )
                if status >= 400:
                    auth_endpoint = _is_auth_diagnostic_url(response_url)
                    if resource_type in {"xhr", "fetch"} and not (auth_endpoint or related):
                        return
                    if not is_same_site and not (self._monitor_external_auth or is_recaptcha):
                        return
                    self._event(
                        "login_browser_http_error",
                        logging.WARNING,
                        status=status,
                        host=host,
                        path=path,
                        method=method,
                        resource_type=resource_type,
                        request_elapsed_ms=request_elapsed_ms,
                    )
                elif related:
                    self._event(
                        "login_browser_submit_response",
                        logging.INFO,
                        status=status,
                        host=host,
                        path=path,
                        method=method,
                        resource_type=resource_type,
                        request_elapsed_ms=request_elapsed_ms,
                    )
            except Exception:  # noqa: BLE001
                pass

        def on_frame_navigated(frame: Any) -> None:
            try:
                if self._page is None or frame != self._page.main_frame:
                    return
                host, path = self._url_location(str(getattr(frame, "url", "") or ""))
                self._event(
                    "login_browser_main_frame_navigated", logging.INFO, host=host, path=path, phase=self.phase
                )
            except Exception:  # noqa: BLE001
                pass

        try:
            self._page.on("console", on_console)
            self._page.on("pageerror", on_page_error)
            self._page.on("request", on_request)
            self._page.on("requestfailed", on_request_failed)
            self._page.on("response", on_response)
            self._page.on("framenavigated", on_frame_navigated)
            self._event("login_browser_diagnostics_attached", logging.INFO)
        except Exception as exc:  # noqa: BLE001
            self._event(
                "login_browser_diagnostics_attach_failed",
                logging.WARNING,
                site=self.site,
                **self._exception_fields(exc),
            )

    def _leaks_secret(self, url: str) -> bool:
        """Detect credentials in URL components without matching short values by substring."""
        if not self._secrets:
            return False
        from urllib.parse import parse_qs, unquote, unquote_plus

        parsed = urlsplit(url)
        query_values = [
            value for values in parse_qs(parsed.query, keep_blank_values=True).values() for value in values
        ]
        raw_query_values = [
            unquote(raw_value)
            for _key, _separator, raw_value in (
                component.partition("=") for component in parsed.query.split("&")
            )
            if _separator
        ]
        path_segments = [
            decoded
            for part in parsed.path.split("/")
            if part
            for decoded in (unquote(part), unquote_plus(part))
        ]
        exact_values = {*query_values, *raw_query_values, *path_segments}
        # Form-encoded controls become complete query/path components. Exact
        # component matching avoids false positives such as OTP "1234" inside
        # an unrelated cache-buster "version=12345".
        return any(secret in exact_values for secret in self._secrets if secret)

    async def _guard_external_request(self, route: Any) -> None:
        """Wrap the request policy and expose failures at the route callback."""
        request = getattr(route, "request", None)
        request_url = str(getattr(request, "url", "") or "")
        host, path = self._url_location(request_url)
        try:
            await self._guard_external_request_impl(route)
        except Exception as exc:  # noqa: BLE001
            self._event(
                "login_browser_route_guard_failed",
                logging.ERROR,
                host=host,
                path=path,
                method=str(getattr(request, "method", "") or ""),
                resource_type=str(getattr(request, "resource_type", "") or ""),
                **self._exception_fields(exc),
            )
            raise

    async def _guard_external_request_impl(self, route: Any) -> None:
        """Block third-party requests; only classify actual navigation/auth traffic."""
        request = route.request
        request_url = str(getattr(request, "url", "") or "")
        if self._leaks_secret(request_url):
            # A password or code in a query string would end up in history and server logs.
            # Log only the redacted destination metadata, never the URL or secret.
            self._secret_in_url = True
            host, path = self._url_location(request_url)
            self._event(
                "login_secret_url_blocked",
                logging.WARNING,
                site=self.site,
                host=host,
                path=path,
                method=str(getattr(request, "method", "") or ""),
                resource_type=str(getattr(request, "resource_type", "") or ""),
                phase=self.phase,
            )
            await route.abort()
            return
        resource_type = str(getattr(request, "resource_type", ""))
        if _is_allowed_recaptcha_resource(request_url, resource_type):
            host, path = self._url_location(request_url)
            self._event(
                "login_browser_recaptcha_request_allowed",
                logging.INFO,
                site=self.site,
                host=host,
                path=path,
                resource_type=resource_type,
                phase=self.phase,
            )
            await route.continue_()
            return
        if not same_site(request_url, self.base_url):
            main_frame_navigation = False
            try:
                main_frame_navigation = bool(request.is_navigation_request()) and (
                    self._page is not None and request.frame == self._page.main_frame
                )
            except Exception:  # noqa: BLE001 - detached frames are non-main-frame requests
                pass
            parsed = urlsplit(request_url)
            auth_target = bool(
                re.search(
                    r"(?:^|[.-])(?:accounts?|identity|auth|sso|login)(?:[.-]|$)",
                    parsed.hostname or "",
                    re.IGNORECASE,
                )
                or re.search(
                    r"/(?:auth|oauth2?|sso|login|log-in|signin|sign-in|token|session|identity|verify|verification|otp)(?:/|$)",
                    parsed.path,
                    re.IGNORECASE,
                )
            )
            external_auth_target = bool(
                main_frame_navigation
                or (
                    self._monitor_external_auth
                    and auth_target
                    and resource_type in {"document", "xhr", "fetch", "script", "websocket"}
                )
            )
            if external_auth_target:
                self._external_request_blocked = True
            self._event(
                "login_browser_external_request_blocked",
                logging.WARNING if external_auth_target else logging.INFO,
                host=urlsplit(request_url).hostname or "",
                path=self._url_location(request_url)[1],
                method=str(getattr(request, "method", "") or "").upper(),
                resource_type=resource_type,
                main_frame_navigation=main_frame_navigation,
                external_auth_target=external_auth_target,
                reason_code="external_auth_target_blocked"
                if external_auth_target
                else "third_party_request_blocked",
                phase=self.phase,
            )
            await route.abort()
            return
        await route.continue_()

    def _scheme_error(self) -> str:
        parts = urlsplit(self.base_url)
        if parts.scheme == "https" or (parts.hostname or "") in {"127.0.0.1", "localhost", "::1"}:
            return ""
        return "صفحهٔ ورود روی HTTP ساده است و رمز رمزنگاری نمی‌شود؛ ورود خودکار مجاز نیست."

    async def _phase_safety_check(self, phase: Any) -> tuple[str, str]:
        started = time.monotonic()
        self._event(
            "login_phase_safety_check_started",
            logging.INFO,
            input_count=len(getattr(phase, "inputs", []) or []),
            pre_click_count=len(getattr(phase, "pre_clicks", []) or []),
            stage="form_safety_check",
        )
        status, message = await self._phase_safety_check_impl(phase)
        self._event(
            "login_phase_safety_check_completed",
            logging.INFO if not status else logging.WARNING,
            status=status or "safe",
            reason_code=status or "same_site_form_verified",
            detail=scrub_sensitive(message)[:120] if message else "",
            elapsed_ms=int((time.monotonic() - started) * 1000),
            stage="form_safety_check",
        )
        return status, message

    async def _phase_safety_check_impl(self, phase: Any) -> tuple[str, str]:
        """Return (status, message); structural ambiguity is blocked but can be relearned."""
        assert self._page is not None
        try:
            selectors = [item.selector for item in phase.inputs]
            details = await self._page.locator(phase.submit_selector).first.evaluate(
                """(submit, payload) => {
                    const selectors = payload.selectors || [];
                    const preClickSelectors = payload.preClickSelectors || [];
                    const submitUnique = document.querySelectorAll(payload.submitSelector).length === 1;
                    const matches = selectors.map(selector => Array.from(document.querySelectorAll(selector)));
                    const selectorsUnique = matches.every(elements => elements.length === 1);
                    const preClicksUnique = preClickSelectors.every(
                        selector => document.querySelectorAll(selector).length === 1
                    );
                    const found = matches.map(elements => elements.length === 1 ? elements[0] : null);
                    const form = submit.form || submit.closest('form');
                    if (!form) {
                        // JavaScript login without a <form>: allowed only when every field exists;
                        // the network guard still blocks any request to another site.
                        return {
                            noForm: true,
                            missing: found.some(el => !el),
                            submitUnique,
                            selectorsUnique,
                            preClicksUnique
                        };
                    }
                    const explicitMethod = submit.getAttribute('formmethod') || form.getAttribute('method') || '';
                    const action = submit.getAttribute('formaction') || form.getAttribute('action') || location.href;
                    const target = (submit.getAttribute('formtarget') || form.getAttribute('target') || '').toLowerCase();
                    const inputsSameForm = found.every(input => {
                        const owner = input && (input.form || input.closest('form'));
                        return Boolean(input && owner === form);
                    });
                    return {
                        action: new URL(action, location.href).href,
                        method: explicitMethod.toLowerCase(),
                        target,
                        inputsSameForm,
                        submitUnique,
                        selectorsUnique,
                        preClicksUnique
                    };
                }""",
                {
                    "selectors": selectors,
                    "submitSelector": phase.submit_selector,
                    "preClickSelectors": phase.pre_clicks,
                },
            )
            if not isinstance(details, dict):
                return (
                    "structural",
                    "ساختار فرم ورود قابل‌خواندن نیست؛ ارسال متوقف شد و مسیر باید دوباره تحلیل شود.",
                )
            if (
                details.get("submitUnique") is False
                or details.get("selectorsUnique") is False
                or details.get("preClicksUnique") is False
            ):
                return (
                    "structural",
                    "انتخابگر فیلد یا دکمهٔ ورود یکتا نیست؛ ارسال متوقف شد و مسیر باید دوباره تحلیل شود.",
                )
            if details.get("noForm"):
                # JavaScript-driven login (no <form>): configured-site routing + the no-secret-in-URL guard apply.
                if details.get("missing"):
                    return (
                        "structural",
                        "یکی از فیلدهای ورود در صفحه پیدا نشد؛ مسیر باید دوباره تحلیل شود.",
                    )
                scheme_error = self._scheme_error()
                return ("unsafe_form", scheme_error) if scheme_error else ("", "")
            method = str(details.get("method") or "").strip().casefold()
            if method not in {"", "get", "post"}:
                return (
                    "unsafe_form",
                    "روش ارسال فرم ورود پشتیبانی و امن نیست؛ ورود خودکار متوقف شد.",
                )
            if not same_site(str(details.get("action") or ""), self.base_url):
                return (
                    "unsafe_form",
                    "فرم ورود اطلاعات را به دامنه یا مبدأ دیگری می‌فرستد؛ رمز به آن ارسال نمی‌شود.",
                )
            if str(details.get("target") or "") not in {"", "_self"}:
                return (
                    "unsafe_form",
                    "فرم ورود در پنجره یا مقصد دیگری باز می‌شود؛ ورود خودکار متوقف شد.",
                )
            if not bool(details.get("inputsSameForm")):
                return (
                    "structural",
                    "فیلدهای ورود و دکمهٔ ارسال متعلق به یک فرم نیستند؛ "
                    "ارسال مسدود شد و مسیر باید دوباره تحلیل شود.",
                )
            scheme_error = self._scheme_error()
            if scheme_error:
                return "unsafe_form", scheme_error
            # Do not cancel the submit event here: many modern login screens use
            # delegated JavaScript handlers even when the HTML form defaults to GET.
            # The request interceptor blocks any actual navigation containing user
            # values before it leaves the browser; this preserves JS-managed POST flows.
            return "", ""
        except Exception as exc:  # noqa: BLE001 - unknown form semantics fail closed
            return (
                "structural",
                f"ساختار فرم ورود قابل‌اعتبارسنجی نیست ({type(exc).__name__})؛ ارسال متوقف شد.",
            )

    async def _phase_safety_error(self, phase: Any) -> str:
        """Backward-compatible message-only wrapper used by callers and focused tests."""
        return (await self._phase_safety_check(phase))[1]

    # ------------------------------------------------------------------ life
    @property
    def expired(self) -> bool:
        return time.monotonic() > self.deadline

    def touch_deadline(self) -> None:
        """Extend the interactive wait window after a valid user response."""
        self.deadline = time.monotonic() + self.timeout_s

    async def close(self) -> None:
        for closer in (getattr(self._browser, "close", None), getattr(self._pw, "stop", None)):
            if closer is not None:
                try:
                    await closer()
                except Exception:  # noqa: BLE001
                    pass
        self._browser = self._pw = self._page = None

    async def open(self) -> LoginOutcome:
        """Open the login page; learn the path when none is known. Returns need_input or a failure."""
        started = time.monotonic()
        target = urlsplit(self.login_url)
        self._event(
            "login_open_started",
            logging.INFO,
            site=self.site,
            route_source="stored" if self.path is not None else "live_dom",
            host=target.hostname or "",
            path=target.path or "",
        )
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self._event("login_open_unavailable", logging.ERROR, site=self.site, reason="playwright_missing")
            return LoginOutcome(
                "transient", "افزونهٔ مرورگر نصب نیست (python -m playwright install chromium)."
            )
        try:
            self._event("login_browser_launch_started", logging.INFO, stage="browser_launch")
            self._pw = await async_playwright().start()
            self._event("login_playwright_started", logging.INFO, stage="browser_launch")
            self._browser = await bs.launch_browser(self._pw)
            if self._browser is None:
                self._event("login_browser_launch_unavailable", logging.ERROR, stage="browser_launch")
                return LoginOutcome("transient", "مرورگر در دسترس نیست (Chromium/Edge/Chrome).")
            options: dict[str, Any] = {"locale": "fa-IR"}
            if self.user_agent.strip():
                options["user_agent"] = self.user_agent.strip()
            context = await self._browser.new_context(**options)
            self._event(
                "login_browser_context_created", logging.INFO, locale="fa-IR", javascript_enabled=True
            )
            await bs._block_page_noise(context)
            # Same-origin-only routing is defence in depth; form destinations are also
            # checked explicitly before any password or OTP is requested.
            await context.route("**/*", self._guard_external_request)
            # Ponisha authenticates API calls with a Bearer JWT while the cookie
            # is an encrypted blob only its JavaScript reads. Capture the token
            # from the site's own request so plain HTTP can use the same login.
            try:
                context.on("request", self._capture_api_token_request)
            except Exception:  # noqa: BLE001 - a listener is an extra, never a blocker
                pass
            self._page = await context.new_page()
            self._page.set_default_timeout(12_000)
            self._attach_browser_diagnostics()
            browser_version = str(getattr(self._browser, "version", "") or "")
            self._event(
                "login_browser_started",
                logging.INFO,
                site=self.site,
                browser_version=browser_version,
                locale="fa-IR",
                javascript_enabled=True,
                route_guard="configured_site_and_subdomains",
            )
            self._event(
                "login_navigation_started",
                logging.INFO,
                host=target.hostname or "",
                path=target.path or "",
                stage="initial_navigation",
            )
            nav = await self._page.goto(self.login_url, wait_until="commit", timeout=30_000)
            self._event(
                "login_navigation_committed",
                logging.INFO,
                http_status=getattr(nav, "status", None),
                stage="initial_navigation",
            )
            settle_started = time.monotonic()
            await bs._settle_page(self._page)
            self._event(
                "login_page_settled", logging.INFO, elapsed_ms=int((time.monotonic() - settle_started) * 1000)
            )
            await self._ensure_hydrated(reload_allowed=True)
            try:
                initial_cookies = await self._page.context.cookies()
                self._initial_cookie_snapshot = {
                    (
                        str(cookie.get("domain") or "").casefold(),
                        str(cookie.get("path") or "/"),
                        str(cookie.get("name") or ""),
                    ): str(cookie.get("value") or "")
                    for cookie in initial_cookies
                    if cookie.get("name")
                }
            except Exception as exc:  # noqa: BLE001 - login still works if cookie inventory is unavailable
                self._event(
                    "login_initial_cookie_snapshot_failed",
                    logging.INFO,
                    site=self.site,
                    **self._exception_fields(exc),
                )
            document_facts = await ll._page_facts(self._page)
            try:
                frame_count = len(self._page.frames)
            except Exception:
                frame_count = 0
            self._event(
                "login_browser_document_ready",
                logging.INFO,
                site=self.site,
                frame_count=frame_count,
                **document_facts,
            )
            current = urlsplit(str(self._page.url))
            self._event(
                "login_navigation_completed",
                logging.DEBUG,
                site=self.site,
                http_status=getattr(nav, "status", None),
                host=current.hostname or "",
                path=current.path or "",
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            if nav is not None and nav.status >= 400:
                self._event(
                    "login_navigation_http_error",
                    logging.WARNING,
                    site=self.site,
                    http_status=nav.status,
                    route_source="stored" if self.path is not None else "live_dom",
                )
                if self.path is not None and nav.status in (404, 410):
                    return LoginOutcome(
                        "structural",
                        f"مسیر ورود ذخیره‌شده دیگر وجود ندارد (HTTP {nav.status}).",
                        path=self.path,
                    )
                return LoginOutcome("transient", f"صفحهٔ ورود باز نشد (HTTP {nav.status}).")
            if not same_site(str(self._page.url), self.base_url) or self._external_request_blocked:
                self._event(
                    "login_open_blocked",
                    logging.WARNING,
                    site=self.site,
                    reason="external_auth",
                    current_host=urlsplit(str(self._page.url)).hostname or "",
                    external_request_blocked=self._external_request_blocked,
                )
                return LoginOutcome(
                    "external_auth",
                    "صفحهٔ ورود به دامنه یا سرویس بیرونی وابسته است؛ اطلاعات حساب به آن مقصد ارسال نمی‌شود.",
                    path=self.path,
                )
            if await ll.has_captcha(self._page):
                self._event("login_open_blocked", logging.WARNING, site=self.site, reason="captcha")
                return LoginOutcome("captcha", "این صفحهٔ ورود کپچا دارد.")
            if self.catalog_mode:
                # Every attempt inspects the live DOM. No model request and no
                # stale per-site selector catalogue are required.
                self.catalog = await ll.discover_login_methods(self._page, None, self.site)
                if self.catalog is None:
                    return LoginOutcome("transient", "فرم ورود از کنترل‌های قابل مشاهده قابل تشخیص نیست.")
                current_path = urlsplit(str(self._page.url)).path or "/login"
                if self.catalog.login_path != current_path:
                    refreshed = await ll.discover_login_methods(self._page, None, self.site)
                    if refreshed is None:
                        return LoginOutcome("transient", "فهرست روش‌های ورود پس از تغییر صفحه تأیید نشد.")
                    self.catalog = refreshed
                # Only the method catalogue is returned here. Detailed selectors and
                # input phases are learned after the user selects one specific method.
                if len(self.catalog.methods) == 1:
                    # Avoid an unnecessary extra Telegram round-trip when only one
                    # safe login method is currently visible.
                    return await self.select_catalog_method(self.catalog.methods[0].id)
                return LoginOutcome(
                    "choose_method",
                    "روش‌های ورود این سایت شناسایی شدند.",
                    options=list(self.catalog.methods),
                    catalog=self.catalog,
                )
            if self.path is not None:
                # Validate every offered method before asking for a password or OTP.
                phases = (
                    [method.phases[0] for method in self.path.methods]
                    if self.path.methods
                    else [self.path.phases[0]]
                )
                selectors = [
                    selector
                    for phase in phases
                    for selector in (
                        *phase.pre_clicks,
                        *(item.selector for item in phase.inputs),
                        phase.submit_selector,
                    )
                ]
                try:
                    missing = [
                        selector for selector in selectors if await self._page.locator(selector).count() != 1
                    ]
                except Exception as exc:  # noqa: BLE001
                    self._event(
                        "login_stored_route_check_error",
                        logging.ERROR,
                        site=self.site,
                        **self._exception_fields(exc),
                    )
                    return LoginOutcome(
                        "structural",
                        f"بررسی ساختار فرم ورود با خطا روبه‌رو شد ({type(exc).__name__}).",
                        path=self.path,
                    )
                if missing:
                    self._event(
                        "login_stored_route_mismatch",
                        logging.WARNING,
                        site=self.site,
                        missing_count=len(missing),
                        selector_sample=scrub_sensitive(missing[0])[:100],
                    )
                    return LoginOutcome(
                        "structural",
                        "ساختار یکی از روش‌های ورود تغییر کرده است؛ پیش از دریافت رمز باید مسیر دوباره تحلیل شود.",
                        path=self.path,
                    )
            if self.path is None:
                if self.llm is None:
                    self._event(
                        "login_learn_unavailable", logging.ERROR, site=self.site, reason="llm_not_configured"
                    )
                    return LoginOutcome("failed", "برای تحلیل صفحهٔ ورود کلید هوش مصنوعی لازم است.")
                learned = await ll.describe_login_page(self._page, self.llm, self.site, hint=self.hint)
                if learned.path is None:
                    status = "captcha" if learned.captcha else "transient" if learned.transient else "failed"
                    self._event(
                        "login_open_learning_failed",
                        logging.ERROR,
                        site=self.site,
                        status=status,
                        reason=learned.reason,
                        elapsed_ms=int((time.monotonic() - started) * 1000),
                    )
                    return LoginOutcome(status, f"صفحهٔ ورود تحلیل نشد ({learned.reason}).")
                self.path, self.learned_live = learned.path, True
                self._event(
                    "login_open_learning_ready",
                    logging.INFO,
                    site=self.site,
                    methods=len(self.path.methods) if self.path.methods else 1,
                    phases=sum(len(method.phases) for method in self.path.methods)
                    if self.path.methods
                    else len(self.path.phases),
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                )
            phases_to_check = (
                [method.phases[0] for method in self.path.methods]
                if self.path.methods
                else [self.path.phases[0]]
            )
            for phase in phases_to_check:
                safety_status, safety_error = await self._phase_safety_check(phase)
                if safety_error:
                    self._event(
                        "login_open_blocked",
                        logging.WARNING,
                        site=self.site,
                        reason=safety_status,
                        detail=scrub_sensitive(safety_error)[:160],
                    )
                    return LoginOutcome(safety_status, safety_error, path=self.path)
            if self.path.methods:
                if len(self.path.methods) == 1:
                    return self.select_method(self.path.methods[0].id)
                self._event(
                    "login_methods_offered", logging.INFO, site=self.site, method_count=len(self.path.methods)
                )
                return LoginOutcome(
                    "choose_method",
                    "چند روش ورود در این سایت شناسایی شد.",
                    options=list(self.path.methods),
                    path=self.path,
                )
            return self._need_input()
        except Exception as exc:  # noqa: BLE001
            log.warning("[LOGIN] open failed site=%s error_type=%s", self.site, type(exc).__name__)
            self._event(
                "login_open_exception",
                logging.ERROR,
                site=self.site,
                **self._exception_fields(exc),
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            return LoginOutcome("transient", f"باز کردن صفحهٔ ورود با خطا متوقف شد ({type(exc).__name__}).")

    async def select_catalog_method(self, method_id: str, *, force_learn: bool = False) -> LoginOutcome:
        """Activate one catalogue choice, then load or learn only that method's detailed route."""
        if self._page is None or self.catalog is None:
            return LoginOutcome("failed", "نشست شناسایی روش ورود در دسترس نیست.")
        method = next((item for item in self.catalog.methods if item.id == method_id), None)
        if method is None:
            return LoginOutcome("failed", "روش ورود انتخاب‌شده در فهرست این سایت وجود ندارد.")
        self.selected_method_id = method.id
        self.selected_version = None
        try:
            if method.trigger_selector:
                try:
                    trigger_count = await self._page.locator(method.trigger_selector).count()
                except Exception:
                    trigger_count = 0
                if trigger_count != 1:
                    refreshed = await ll.discover_login_methods(self._page, None, self.site)
                    if refreshed is None:
                        return LoginOutcome(
                            "transient",
                            "گزینهٔ انتخاب این روش تغییر کرده و فهرست جدید هنوز قابل تأیید نیست.",
                        )
                    self.catalog = refreshed
                    return LoginOutcome(
                        "choose_method",
                        "فهرست روش‌های ورود سایت به‌روز شد.",
                        options=list(refreshed.methods),
                        catalog=refreshed,
                    )
                await self._page.locator(method.trigger_selector).click(timeout=bs._STEP_TIMEOUT_MS)
                await asyncio.sleep(0.5)
                if self._external_request_blocked or not same_site(str(self._page.url), self.base_url):
                    return LoginOutcome(
                        "external_auth",
                        "این روش صفحه را به سرویس بیرونی هدایت کرد؛ اطلاعات حساب به آن مقصد ارسال نمی‌شود.",
                    )
            known = None if force_learn else self.method_routes.get(method.id)
            if known is not None:
                version, path = known
                if path.active_method_id == method.id:
                    selectors = [
                        selector
                        for phase in path.phases
                        for selector in (
                            *phase.pre_clicks,
                            *(item.selector for item in phase.inputs),
                            phase.submit_selector,
                        )
                    ]
                    missing = []
                    for selector in selectors:
                        try:
                            if await self._page.locator(selector).count() != 1:
                                missing.append(selector)
                        except Exception:
                            missing.append(selector)
                    if not missing:
                        for phase in path.phases:
                            status, error = await self._phase_safety_check(phase)
                            if error:
                                return LoginOutcome(status, error, path=path)
                        self.path = path
                        self.selected_version = version
                        self.learned_live = False
                        self.phase = 0
                        return self._need_input()
                    self._event(
                        "login_method_route_mismatch",
                        logging.WARNING,
                        site=self.site,
                        method_id=method.id,
                        missing_count=len(missing),
                    )
                    self.selected_version = version
                    return LoginOutcome(
                        "structural",
                        "ساختار مسیر همین روش تغییر کرده است و باید دوباره تحلیل شود.",
                        path=path,
                    )
            learned = await ll.describe_selected_login_method(self._page, None, self.site, method)
            if learned.path is None:
                status = "captcha" if learned.captcha else "transient"
                self._event(
                    "login_method_route_learning_incomplete",
                    logging.WARNING,
                    site=self.site,
                    method_id=method.id,
                    reason=learned.reason[:100],
                )
                return LoginOutcome(
                    status,
                    "جزئیات این روش هنوز با اطمینان قابل تحلیل نیست؛ مسیر تأییدنشده ذخیره نخواهد شد.",
                )
            for phase in learned.path.phases:
                safety_status, safety_error = await self._phase_safety_check(phase)
                if safety_error:
                    return LoginOutcome(
                        safety_status,
                        safety_error,
                        path=learned.path,
                    )
            self.path = learned.path
            self.learned_live = True
            self.phase = 0
            return self._need_input()
        except Exception as exc:  # noqa: BLE001
            self._event(
                "login_method_selection_failed",
                logging.WARNING,
                site=self.site,
                method_id=method.id,
                **self._exception_fields(exc),
            )
            return LoginOutcome("transient", "انتخاب و تحلیل این روش موقتاً کامل نشد.")

    def select_method(self, method_id: str) -> LoginOutcome:
        """Select one AI-verified method without changing other saved alternatives."""
        self._event("login_method_selected", logging.INFO, site=self.site, method_id=method_id)
        assert self.path is not None
        method = next((item for item in self.path.methods if item.id == method_id), None)
        if method is None:
            return LoginOutcome("failed", "روش ورود انتخاب‌شده در مسیر ذخیره‌شده وجود ندارد.")
        self.phase = 0
        self.path = self.path.model_copy(
            update={
                "active_method_id": method.id,
                "phases": method.phases,
                "logged_in_markers": method.logged_in_markers,
                "user_note": method.user_note,
                "expects_more": method.expects_more,
            }
        )
        return self._need_input()

    def _need_input(self) -> LoginOutcome:
        assert self.path is not None
        # The clock measures how long the user has to answer this screen, not the
        # time spent on earlier LLM analysis or previous login phases.
        self.deadline = time.monotonic() + self.timeout_s
        phase = self.path.phases[self.phase]
        self._event(
            "login_input_requested",
            logging.INFO,
            phase=self.phase,
            input_count=len(phase.inputs),
            input_kinds=[item.kind for item in phase.inputs],
            timeout_s=self.timeout_s,
            stage="await_user_input",
        )
        return LoginOutcome(
            "need_input", inputs=list(phase.inputs), path=self.path, user_note=self.path.user_note
        )

    # ---------------------------------------------------------------- submit
    async def _ensure_hydrated(self, *, reload_allowed: bool) -> bool:
        """True when the login page is interactive; may reload once (never after secrets were typed)."""
        page = self._page
        if page is None:
            return True
        for attempt in (1, 2):
            state, elapsed = await bs._wait_hydrated(page, 30.0 if attempt == 1 else 40.0)
            self._event(
                "login_hydration_checked",
                logging.INFO if state != "timeout" else logging.WARNING,
                site=self.site,
                state=state,
                attempt=attempt,
                elapsed_ms=elapsed,
            )
            if state != "timeout":
                return True
            if not reload_allowed or attempt == 2:
                break
            try:
                await page.reload(wait_until="commit", timeout=30_000)
                await bs._settle_page(page)
            except Exception as exc:  # noqa: BLE001
                self._event("login_hydration_reload_failed", logging.WARNING, **self._exception_fields(exc))
                break
        return state != "timeout"

    async def submit(self, values: list[str]) -> LoginOutcome:
        started = time.monotonic()
        self._submit_id = obs.new_id("sub-")
        self._submit_started_monotonic = started
        if self._page is None or self.path is None:
            return LoginOutcome("failed", "نشست ورود بسته شده است؛ دوباره شروع کن.")
        if self.expired:
            self._event(
                "login_submit_rejected",
                logging.WARNING,
                site=self.site,
                reason="session_expired",
                phase=self.phase,
                input_count=len(self.path.phases[self.phase].inputs),
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            return LoginOutcome(
                "transient",
                "زمان انتظار پاسخ تمام شد؛ برای امنیت نشست ورود بسته شد. دوباره /market را اجرا کن.",
            )
        page, phase = self._page, self.path.phases[self.phase]
        submit_click_started = False
        url_before_click = ""
        self._event(
            "login_submit_started",
            logging.INFO,
            site=self.site,
            phase=self.phase,
            input_count=len(phase.inputs),
            pre_click_count=len(phase.pre_clicks),
            input_kinds=[item.kind for item in phase.inputs],
            stage="submit_started",
        )
        if len(values) != len(phase.inputs):
            self._event(
                "login_submit_rejected",
                logging.WARNING,
                site=self.site,
                reason="input_count_mismatch",
                expected=len(phase.inputs),
                received=len(values),
            )
            return LoginOutcome("failed", "تعداد مقدارها با فرم ورود نمی‌خواند.")
        # Persian digits / spaces / zero-width characters must not make a correct
        # number look wrong to the site. Only the *shape* is ever logged.
        values = [
            normalize_login_value(item.kind, value) for item, value in zip(phase.inputs, values, strict=True)
        ]
        self._last_input_shapes = {
            item.kind: value_shape(value)
            for item, value in zip(phase.inputs, values, strict=True)
            if item.kind in {"identifier", "otp"}
        }
        safety_status, safety_error = await self._phase_safety_check(phase)
        if safety_error:
            self._event(
                "login_submit_blocked",
                logging.WARNING,
                site=self.site,
                reason=safety_status,
                detail=scrub_sensitive(safety_error)[:160],
            )
            return LoginOutcome(safety_status, safety_error, path=self.path)
        try:
            for selector in phase.pre_clicks:
                await page.locator(selector).first.click(timeout=bs._STEP_TIMEOUT_MS)
                await asyncio.sleep(0.3)
                if self._external_request_blocked or not same_site(str(page.url), self.base_url):
                    self._event(
                        "login_submit_blocked",
                        logging.WARNING,
                        site=self.site,
                        reason="external_auth_after_method_switch",
                        current_host=urlsplit(str(page.url)).hostname or "",
                        external_request_blocked=self._external_request_blocked,
                    )
                    return LoginOutcome(
                        "external_auth",
                        "انتخاب روش ورود صفحه را به مقصد بیرونی هدایت کرد؛ اطلاعات حساب ارسال نمی‌شود.",
                        path=self.path,
                    )
            # A tab or method switch may replace the form after the first check.
            safety_status, safety_error = await self._phase_safety_check(phase)
            if safety_error:
                self._event(
                    "login_submit_blocked",
                    logging.WARNING,
                    site=self.site,
                    reason=f"{safety_status}_after_method_switch",
                    detail=scrub_sensitive(safety_error)[:160],
                )
                return LoginOutcome(safety_status, safety_error, path=self.path)
            if not await self._ensure_hydrated(reload_allowed=False):
                return LoginOutcome(
                    "transient",
                    "صفحهٔ ورود سایت کامل بارگذاری نشد (اینترنت یا پروکسی کند است). چند لحظه بعد دوباره تلاش کن.",
                    path=self.path,
                )
            self._secrets = [v for v in values if v]
            self._secret_in_url = False
            for input_index, (item, value) in enumerate(zip(phase.inputs, values, strict=True)):
                self._event(
                    "login_submit_input_fill_started",
                    logging.INFO,
                    input_index=input_index,
                    input_kind=item.kind,
                    stage="fill_input",
                )
                control = page.locator(item.selector).first
                await control.wait_for(state="visible", timeout=6_000)
                # Login identifiers, passwords and OTPs are text values even when
                # they contain only digits; never apply bid-amount formatting here.
                await bs._human_fill_input(page, control, "text", value)
                self._event(
                    "login_submit_input_fill_completed",
                    logging.INFO,
                    input_index=input_index,
                    input_kind=item.kind,
                    stage="fill_input",
                )
            # Re-check the form after all values are filled but before any submit event.
            safety_status, safety_error = await self._phase_safety_check(phase)
            if safety_error:
                self._event(
                    "login_submit_blocked",
                    logging.WARNING,
                    site=self.site,
                    reason=f"{safety_status}_after_fill",
                    detail=scrub_sensitive(safety_error)[:160],
                )
                return LoginOutcome(safety_status, safety_error, path=self.path)
            if self._external_request_blocked or not same_site(str(page.url), self.base_url):
                self._event(
                    "login_submit_blocked",
                    logging.WARNING,
                    site=self.site,
                    reason="external_auth_before_submit",
                    current_host=urlsplit(str(page.url)).hostname or "",
                    external_request_blocked=self._external_request_blocked,
                )
                return LoginOutcome(
                    "external_auth",
                    "مقصد ورود پس از تکمیل فرم تغییر کرد؛ اطلاعات حساب ارسال نمی‌شود.",
                    path=self.path,
                )
            # Only traffic triggered by the actual form submission is considered an
            # external-auth dependency. Page-load trackers were already blocked above.
            self._external_request_blocked = False
            self._submit_request_count = 0
            self._submit_request_method = ""
            self._submit_request_path = ""
            self._submit_navigation_seen = False
            self._last_next_phase_probe_elapsed = float("-inf")
            self._same_form_after_submit_logged = False
            # Snapshot only auth-candidate cookies immediately before this
            # phase's click; earlier phases may have set temporary challenge state.
            try:
                current_cookies = await page.context.cookies()
                self._submit_cookie_snapshot = {
                    (
                        str(cookie.get("domain") or "").casefold(),
                        str(cookie.get("path") or "/"),
                        str(cookie.get("name") or ""),
                    ): str(cookie.get("value") or "")
                    for cookie in current_cookies
                    if _is_auth_cookie(cookie, urlsplit(self.base_url).hostname or "")
                }
            except Exception as exc:  # noqa: BLE001 - fail closed on cookie evidence
                self._submit_cookie_snapshot = None
                self._event(
                    "login_submit_cookie_snapshot_failed",
                    logging.INFO,
                    site=self.site,
                    phase=self.phase,
                    **self._exception_fields(exc),
                )
            url_before_click = str(page.url)
            self._event(
                "login_submit_click_started",
                logging.INFO,
                host=urlsplit(url_before_click).hostname or "",
                path=urlsplit(url_before_click).path or "",
                stage="submit_click",
            )
            self._monitor_external_auth = True
            submit_click_started = True
            await page.locator(phase.submit_selector).first.click(timeout=_LOGIN_CLICK_TIMEOUT_MS)
            self._event(
                "login_submit_click_completed",
                logging.INFO,
                request_count=self._submit_request_count,
                navigation_seen=self._submit_navigation_seen,
                stage="submit_click",
            )
        except Exception as exc:  # noqa: BLE001 - preserve outcomes if the click already caused navigation
            error_type = type(exc).__name__
            if not submit_click_started:
                self._monitor_external_auth = False
                self._event(
                    "login_submit_exception",
                    logging.ERROR,
                    site=self.site,
                    stage="before_submit_click",
                    **self._exception_fields(exc),
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                )
                return LoginOutcome(
                    "structural",
                    f"آماده‌سازی فرم ورود کامل نشد ({error_type}).",
                    path=self.path,
                )
            url_after_click = str(getattr(page, "url", "") or "")
            url_changed = bool(url_after_click and url_before_click and url_after_click != url_before_click)
            submit_visible = False
            try:
                submit_locator = page.locator(phase.submit_selector).first
                submit_visible = bool(await submit_locator.count() and await submit_locator.is_visible())
            except Exception:  # noqa: BLE001 - a navigation may detach the previous form
                pass
            click_may_have_fired = bool(
                error_type == "TimeoutError"
                and (
                    self._submit_request_count > 0
                    or self._submit_navigation_seen
                    or url_changed
                    or not submit_visible
                )
            )
            click_effect_seen = bool(
                self._submit_request_count > 0 or self._submit_navigation_seen or url_changed
            )
            self._event(
                "login_submit_click_interrupted",
                (
                    logging.INFO
                    if click_effect_seen
                    else logging.WARNING
                    if click_may_have_fired
                    else logging.ERROR
                ),
                site=self.site,
                **self._exception_fields(exc),
                elapsed_ms=int((time.monotonic() - started) * 1000),
                request_count=self._submit_request_count,
                request_method=self._submit_request_method,
                request_path=self._submit_request_path,
                url_changed=url_changed,
                submit_still_visible=submit_visible,
                continuing_to_observe=click_may_have_fired,
            )
            if not click_may_have_fired:
                self._monitor_external_auth = False
                return LoginOutcome(
                    "structural",
                    f"دکمهٔ ارسال فرم ورود قابل کلیک نبود ({error_type}).",
                    path=self.path,
                )
        try:
            outcome = await self._after_submit()
            page_host, page_path = self._url_location(str(getattr(page, "url", "") or ""))
            self._event(
                "login_submit_completed",
                logging.INFO if outcome.status in {"ok", "need_input"} else logging.WARNING,
                site=self.site,
                status=outcome.status,
                phase=self.phase,
                elapsed_ms=int((time.monotonic() - started) * 1000),
                next_input_count=len(outcome.inputs),
                request_count=self._submit_request_count,
                request_method=self._submit_request_method,
                request_path=self._submit_request_path,
                navigation_seen=self._submit_navigation_seen,
                page_host=page_host,
                page_path=page_path,
            )
            if self._secret_in_url:
                self._event("login_submit_blocked", logging.ERROR, site=self.site, reason="secret_in_url")
                return LoginOutcome(
                    "unsafe_form",
                    "سایت می‌خواست رمز یا کد را در آدرس صفحه بفرستد؛ ربات مانع شد.",
                    path=self.path,
                )
            return outcome
        finally:
            self._monitor_external_auth = False
            self._secrets = []

    async def _logged_in(self, elapsed: float) -> bool:
        """Require positive evidence from the actual post-submit page, not just a redirect."""
        assert self.path is not None and self._page is not None
        page = self._page
        try:
            body = str(await page.evaluate("() => (document.body ? document.body.innerText : '')"))
            folded = " ".join(body.casefold().split())
            # Model-suggested markers are only candidates; each must occur in the
            # real response. Generic markers are a conservative fallback for sites
            # whose login page did not expose a post-login label before authentication.
            explicit_logout_markers = [
                marker
                for marker in self.path.logged_in_markers
                if re.search(r"(خروج|logout|log\s*out|sign\s*out)", marker, re.IGNORECASE)
            ]
            marker_candidates = [
                *explicit_logout_markers,
                "خروج از حساب",
                "خروج",
                "logout",
                "log out",
                "sign out",
            ]
            explicit_logout = any(marker.casefold() in folded for marker in marker_candidates if marker)

            # A marker alone is not sufficient if a login control is still visible.
            # The old selector may legitimately disappear after a successful redirect,
            # so a missing selector is not treated as an authentication failure.
            for item in self.path.phases[self.phase].inputs:
                try:
                    locator = page.locator(item.selector).first
                    if await locator.count() and await locator.is_visible():
                        host, path = self._url_location(str(page.url))
                        self._auth_evidence("login_input_still_visible", host=host, path=path)
                        return False
                except Exception:  # noqa: BLE001 - an obsolete selector is not visible evidence
                    continue
            if explicit_logout:
                host, path = self._url_location(str(page.url))
                self._auth_evidence("explicit_logout_marker_visible", host=host, path=path)
                return True

            current_path = urlsplit(str(page.url)).path.rstrip("/") or "/"
            login_path = urlsplit(urljoin(self.base_url, self.path.login_path)).path.rstrip("/") or "/"
            # Sites such as Ponisha split login into /login, /login/password,
            # /login/otp and similar routes. A URL change within an auth flow is
            # a next step, never proof that the account is authenticated.
            auth_route = re.search(
                r"(?:^|/)(?:login|log-?in|sign-?in|auth|verify|verification|otp|challenge|two-factor)(?:/|$)",
                current_path,
                re.IGNORECASE,
            )
            if current_path == login_path or auth_route:
                host, path = self._url_location(str(page.url))
                self._auth_evidence("authentication_route_still_active", host=host, path=path)
                return False
            # The downstream adapter is the final authority, but a route change
            # alone is not evidence that authentication succeeded: SPAs can push a
            # dashboard URL before an auth request is accepted. Require a changed
            # first-party, non-CSRF cookie when no explicit logout marker is visible.
            cookies = await page.context.cookies()
            current = {
                (
                    str(cookie.get("domain") or "").casefold(),
                    str(cookie.get("path") or "/"),
                    str(cookie.get("name") or ""),
                ): str(cookie.get("value") or "")
                for cookie in cookies
                if _is_auth_cookie(cookie, urlsplit(self.base_url).hostname or "")
            }
            baseline = self._submit_cookie_snapshot
            changed_count = sum(
                1
                for key, value in current.items()
                if baseline is not None and (key not in baseline or baseline.get(key) != value)
            )
            cookie_changed = baseline is not None and changed_count > 0
            host, path = self._url_location(str(page.url))
            self._auth_evidence(
                "first_party_auth_cookie_changed" if cookie_changed else "no_positive_auth_evidence",
                host=host,
                path=path,
                baseline_cookie_count=len(baseline or {}),
                current_auth_cookie_count=len(current),
                changed_cookie_count=changed_count,
            )
            return cookie_changed
        except Exception as exc:  # noqa: BLE001 - navigating
            host, path = self._url_location(str(getattr(page, "url", "") or ""))
            self._event(
                "login_auth_evidence_probe_failed",
                logging.WARNING,
                host=host,
                path=path,
                **self._exception_fields(exc),
            )
            return False

    async def _record_submit_state(self) -> dict[str, Any]:
        """Log submit-control readiness without reading or retaining any input values.

        Returns the recorded state (empty when it could not be read).
        """
        assert self.path is not None and self._page is not None
        safe_state: dict[str, Any] = {}
        selector = self.path.phases[self.phase].submit_selector
        script = """
        (selector) => {
          let submit = null;
          try { submit = document.querySelector(String(selector || '')); } catch (_) {}
          const visible = (el) => {
            if (!el) return false;
            const rect = el.getBoundingClientRect();
            const style = getComputedStyle(el);
            return rect.width > 0 && rect.height > 0
              && style.display !== 'none' && style.visibility !== 'hidden';
          };
          const form = submit ? (submit.form || submit.closest('form')) : null;
          const captchaSelector = 'iframe[src*="recaptcha"],iframe[src*="hcaptcha"],'
            + 'iframe[src*="turnstile"],iframe[src*="captcha"],.g-recaptcha,.h-captcha,'
            + '.cf-turnstile,[data-sitekey],input[name*="captcha" i]';
          const requiredInvalidCount = form
            ? Array.from(form.elements || []).filter((el) =>
                el.required && el.validity && !el.validity.valid
              ).length
            : 0;
          const ariaDisabled = submit
            ? String(submit.getAttribute('aria-disabled') || '').toLowerCase() === 'true'
            : false;
          return {
            submit_present: Boolean(submit),
            submit_visible: visible(submit),
            submit_disabled: Boolean(submit && submit.disabled),
            submit_aria_disabled: ariaDisabled,
            submit_enabled: Boolean(submit && !submit.disabled && !ariaDisabled),
            submit_tag: submit ? submit.tagName.toLowerCase() : '',
            submit_type: submit ? String(submit.getAttribute('type') || '').toLowerCase() : '',
            form_present: Boolean(form),
            form_method: form ? String(form.getAttribute('method') || 'get').toLowerCase() : '',
            required_invalid_count: requiredInvalidCount,
            captcha_widget_count: document.querySelectorAll(captchaSelector).length,
            grecaptcha_available: Boolean(window.grecaptcha),
            recaptcha_script_present: Array.from(document.scripts || [])
              .some((item) => /recaptcha\\/api\\.js/i.test(String(item.src || '')))
          };
        }
        """
        try:
            state = await self._page.evaluate(script, selector)
            if not isinstance(state, dict):
                state = {}
            allowed = {
                "submit_present",
                "submit_visible",
                "submit_disabled",
                "submit_aria_disabled",
                "submit_enabled",
                "submit_tag",
                "submit_type",
                "form_present",
                "form_method",
                "required_invalid_count",
                "captcha_widget_count",
                "grecaptcha_available",
                "recaptcha_script_present",
            }
            safe_state = {key: value for key, value in state.items() if key in allowed}
            self._event(
                "login_submit_state_captured",
                logging.INFO,
                site=self.site,
                phase=self.phase,
                **safe_state,
            )
        except Exception as exc:  # noqa: BLE001 - diagnostics must never interrupt login
            self._event(
                "login_submit_state_capture_failed",
                logging.INFO,
                site=self.site,
                phase=self.phase,
                **self._exception_fields(exc),
            )
        return safe_state

    async def _visible_validation_messages(self) -> list[str]:
        """The site's own visible validation text (sanitised); never raises."""
        if self._page is None:
            return []
        try:
            raw = await self._page.evaluate(_VALIDATION_SCRIPT)
        except Exception:  # noqa: BLE001 - diagnostics must never interrupt login
            return []
        messages: list[str] = []
        for item in raw if isinstance(raw, list) else []:
            text = sanitize_validation_text(str(item))
            if text and text not in messages:
                messages.append(text)
        return messages[:3]

    async def _after_submit(self) -> LoginOutcome:
        assert self.path is not None and self._page is not None
        page, start = self._page, time.monotonic()
        self._event(
            "login_after_submit_started", logging.INFO, phase=self.phase, observation_window_s=_SETTLE_S
        )
        last_checkpoint = 0.0
        last_observed_url = ""
        while (elapsed := time.monotonic() - start) < _SETTLE_S:
            if self._secret_in_url:
                return LoginOutcome(
                    "unsafe_form",
                    "سایت می‌خواست اطلاعات ورود را در آدرس صفحه ارسال کند؛ درخواست پیش از خروج از مرورگر مسدود شد.",
                    path=self.path,
                )
            await asyncio.sleep(0.5)
            current_url = str(getattr(page, "url", "") or "")
            if current_url != last_observed_url or elapsed - last_checkpoint >= 2.0:
                host, path = self._url_location(current_url)
                self._event(
                    "login_after_submit_checkpoint",
                    logging.INFO,
                    phase=self.phase,
                    elapsed_ms=int(elapsed * 1000),
                    host=host,
                    path=path,
                    url_changed=current_url != last_observed_url,
                    request_count=self._submit_request_count,
                    request_method=self._submit_request_method,
                    request_path=self._submit_request_path,
                    navigation_seen=self._submit_navigation_seen,
                    external_request_blocked=self._external_request_blocked,
                    stage="observe_post_submit",
                )
                last_observed_url, last_checkpoint = current_url, elapsed
            # Never submit or continue credentials on an external identity provider.
            if not same_site(str(page.url), self.base_url) or self._external_request_blocked:
                self._event(
                    "login_after_submit_stopped",
                    logging.WARNING,
                    reason_code="external_auth_dependency",
                    phase=self.phase,
                    external_request_blocked=self._external_request_blocked,
                )
                return LoginOutcome(
                    "external_auth",
                    "سایت به دامنهٔ ورود بیرونی وابسته است؛ اطلاعات حساب به آن دامنه ارسال نمی‌شود.",
                    path=self.path,
                )
            if await ll.has_captcha(page):
                host, path = self._url_location(str(page.url))
                self._event(
                    "login_after_submit_stopped",
                    logging.WARNING,
                    reason_code="captcha_detected",
                    phase=self.phase,
                    host=host,
                    path=path,
                )
                return LoginOutcome("captcha", "سایت بعد از ارسال کپچا نشان داد.", path=self.path)
            if await self._logged_in(elapsed):
                self._event(
                    "login_after_submit_auth_evidence_positive",
                    logging.INFO,
                    phase=self.phase,
                    reason_code=self._last_auth_evidence_reason,
                )
                return await self._success()
            # A concrete site error is stronger evidence than a speculative next-screen
            # analysis. Do not spend another LLM call trying to discover an OTP screen
            # when the page already says that the submitted value was rejected.
            notices = await bs._visible_notices(page)
            rejection = next((notice for notice in notices if _is_explicit_auth_rejection(notice)), "")
            if rejection and elapsed > 2.0:
                self._event(
                    "login_submit_auth_rejected",
                    logging.WARNING,
                    site=self.site,
                    phase=self.phase,
                    reason_code="explicit_credential_or_code_rejection",
                )
                return LoginOutcome(
                    "bad_login",
                    "سایت صریحاً اعلام کرد شناسه، گذرواژه یا کد واردشده پذیرفته نشده است.",
                    path=self.path,
                )
            nxt = await self._next_screen(elapsed)
            if nxt is not None:
                return nxt
        submit_state = await self._record_submit_state()
        if not self._submit_request_count and (
            submit_state.get("submit_disabled") or submit_state.get("submit_aria_disabled")
        ):
            # The site itself refused to enable the button: its own front-end
            # validation rejected what was typed, so nothing was ever sent.
            messages = await self._visible_validation_messages()
            shapes = dict(getattr(self, "_last_input_shapes", {}) or {})
            self._event(
                "login_submit_blocked_by_form_validation",
                logging.WARNING,
                site=self.site,
                phase=self.phase,
                reason_code="submit_disabled_by_form_validation",
                site_validation_messages=messages,
                input_shapes=shapes,
                required_invalid_count=submit_state.get("required_invalid_count"),
                final_path=self._url_location(str(getattr(page, "url", "") or ""))[1],
            )
            return LoginOutcome(
                "invalid_input",
                " | ".join(messages),
                path=self.path,
                user_note=_input_shape_hint(shapes),
            )
        reason_code = (
            "first_party_submit_request_no_auth_transition"
            if self._submit_request_count
            else "no_first_party_submit_request_observed"
        )
        self._event(
            "login_submit_unconfirmed",
            logging.WARNING,
            site=self.site,
            phase=self.phase,
            reason_code=reason_code,
            request_count=self._submit_request_count,
            request_method=self._submit_request_method,
            request_path=self._submit_request_path,
            elapsed_ms=int((time.monotonic() - start) * 1000),
            final_host=self._url_location(str(getattr(page, "url", "") or ""))[0],
            final_path=self._url_location(str(getattr(page, "url", "") or ""))[1],
            navigation_seen=self._submit_navigation_seen,
            stage="observe_post_submit",
        )
        return LoginOutcome(
            "transient",
            "سایت نتیجهٔ ورود را تأیید نکرد؛ اطلاعات واردشده لزوماً اشتباه نیست.",
            path=self.path,
        )

    async def _unexpected_login_input_screen(self) -> bool:
        """Detect a newly-rendered authentication step from its visible DOM evidence."""
        assert self.path is not None and self._page is not None
        selectors = [item.selector for item in self.path.phases[self.phase].inputs]
        try:
            return bool(
                await self._page.evaluate(
                    """(previousSelectors) => {
                        const visible = (el) => {
                            if (!el) return false;
                            const rect = el.getBoundingClientRect();
                            const style = getComputedStyle(el);
                            return rect.width > 0 && rect.height > 0
                                && style.display !== 'none' && style.visibility !== 'hidden';
                        };
                        const previous = new Set();
                        for (const selector of (previousSelectors || [])) {
                            try {
                                const element = document.querySelector(selector);
                                if (element) previous.add(element);
                            } catch (_) {}
                        }
                        const currentInputs = [...document.querySelectorAll(
                            'input:not([type="hidden"]),textarea,select'
                        )].filter(visible);
                        const newInputs = currentInputs.filter(element => !previous.has(element));
                        const path = location.pathname || '';
                        const authPath = /login|log-in|signin|sign-in|auth|verify|verification|otp|challenge/i.test(path);
                        const pageText = (document.title || '') + ' '
                            + (document.body ? document.body.innerText.slice(0, 1200) : '');
                        const authNotice = /کد.{0,18}(?:تایید|تأیید)|(?:تایید|تأیید).{0,18}کد|verification code|one.?time code|security code|enter code/i.test(pageText);
                        if (!newInputs.length && !authNotice) return false;
                        return authPath || authNotice;
                    }""",
                    selectors,
                )
            )
        except Exception as exc:  # noqa: BLE001 - optional detection must not interrupt login
            self._event(
                "login_next_phase_probe_error",
                logging.INFO,
                site=self.site,
                **self._exception_fields(exc),
            )
            return False

    async def _next_screen(self, elapsed: float) -> LoginOutcome | None:
        assert self.path is not None and self._page is not None
        page = self._page
        if self.phase + 1 < len(self.path.phases):
            nxt = self.path.phases[self.phase + 1]
            try:
                if await page.locator(nxt.inputs[0].selector).first.is_visible():
                    self.phase += 1
                    return self._need_input()
            except Exception:  # noqa: BLE001
                return None
            return None
        if elapsed <= 1.5:
            return None
        if elapsed - self._last_next_phase_probe_elapsed < _NEXT_PHASE_PROBE_INTERVAL_S:
            return None
        self._last_next_phase_probe_elapsed = elapsed

        # Inspect the live form after every submit. Comparing semantic field
        # signatures (selector + kind) also detects SPAs that reuse the same
        # input element but change it from username/password to an OTP field.
        self._event(
            "login_next_phase_probe_started", logging.INFO, elapsed_ms=int(elapsed * 1000), phase=self.phase
        )
        phase, more, reason = await ll.describe_next_phase(page, None, site=self.site)
        self._event(
            "login_next_phase_probe_completed",
            logging.INFO,
            next_phase_detected=phase is not None,
            expects_more=more,
            reason_code=reason or ("next_phase_detected" if phase is not None else "no_next_phase"),
            input_count=len(phase.inputs) if phase is not None else 0,
            input_kinds=[item.kind for item in phase.inputs] if phase is not None else [],
            elapsed_ms=int(elapsed * 1000),
        )
        if phase is not None:
            current_signature = [
                (item.selector, item.kind, item.label) for item in self.path.phases[self.phase].inputs
            ]
            next_signature = [(item.selector, item.kind, item.label) for item in phase.inputs]
            if next_signature == current_signature:
                if not self._same_form_after_submit_logged:
                    self._event(
                        "login_runtime_same_form_after_submit",
                        logging.INFO,
                        site=self.site,
                        phase=self.phase,
                        input_count=len(phase.inputs),
                        request_count=self._submit_request_count,
                    )
                    self._same_form_after_submit_logged = True
                return None
            self._event(
                "login_runtime_next_phase_detected",
                logging.INFO,
                site=self.site,
                phase=self.phase + 1,
                input_count=len(phase.inputs),
                input_kinds=[item.kind for item in phase.inputs],
                llm_used=False,
            )
            if len(self.path.phases) >= 3:
                self._event(
                    "login_runtime_phase_limit_reached",
                    logging.WARNING,
                    site=self.site,
                    phase_count=len(self.path.phases),
                    source="live_dom",
                )
                return LoginOutcome(
                    "transient",
                    "این سایت بیش از سه مرحلهٔ ورود دارد و این نوع ورود فعلاً به‌صورت خودکار پشتیبانی نمی‌شود.",
                    path=self.path,
                )
            safety_status, safety_error = await self._phase_safety_check(phase)
            if safety_error:
                return LoginOutcome(safety_status, safety_error, path=self.path)
            self.path = self.path.model_copy(
                update={"phases": [*self.path.phases, phase], "expects_more": more}
            )
            self.phase += 1
            self.learned_live = True
            return self._need_input()

        # If the first phase explicitly expects another screen or the page shows
        # a newly rendered auth prompt, an unrecognized form is unsupported.
        # A normal failed login keeps the same fields and simply waits for the
        # explicit rejection classifier / timeout below.
        discover_unpredicted_phase = await self._unexpected_login_input_screen()
        if self.path.expects_more or discover_unpredicted_phase:
            self._event(
                "login_runtime_next_phase_unrecognized",
                logging.WARNING,
                site=self.site,
                phase=self.phase,
                reason_code=reason or "no_next_phase",
                source="live_dom",
            )
            return LoginOutcome(
                "transient",
                "فرم مرحلهٔ بعدی ورود از روی کنترل‌های قابل‌مشاهده با اطمینان قابل‌شناسایی نیست؛ "
                "برای جلوگیری از ارسال اشتباه اطلاعات، ورود خودکار این صفحه متوقف شد.",
                path=self.path,
            )
        return None

    async def _success(self) -> LoginOutcome:
        assert self._page is not None
        host = urlsplit(self.base_url).hostname or ""
        cookies = await self._page.context.cookies()
        # The site adapter is the authority on whether the session works. Export
        # first-party auth-candidate cookies, allowing custom names while excluding
        # known CSRF, analytics, consent and preference cookies.
        eligible = [
            cookie
            for cookie in cookies
            if (
                _is_auth_cookie(cookie, host)
                and (not cookie.get("secure") or urlsplit(self.base_url).scheme == "https")
            )
        ]
        # Prefer root-path cookies when duplicate names exist; the downstream HTTP
        # adapter accepts a Cookie header rather than a browser cookie database.
        eligible.sort(
            key=lambda cookie: (str(cookie.get("path") or "/") != "/", len(str(cookie.get("path") or "/")))
        )
        jar_by_name: dict[str, str] = {}
        for cookie in eligible:
            jar_by_name.setdefault(str(cookie["name"]), f"{cookie['name']}={cookie['value']}")
        jar = list(jar_by_name.values())
        if not jar:
            self._event(
                "login_session_cookie_not_identified",
                logging.WARNING,
                site=self.site,
                same_site_cookie_count=sum(
                    bool(cookie.get("name")) and _cookie_matches(str(cookie.get("domain", "")), host)
                    for cookie in cookies
                ),
                auth_candidate_cookie_count=sum(_is_auth_cookie(cookie, host) for cookie in cookies),
                reason_code="no_first_party_cookies_for_http_adapter",
            )
            return LoginOutcome(
                "failed",
                "ورود مرورگر انجام شد، اما سایت نشست کوکی قابل‌استفاده برای اتصال به آداپتور صادر نکرد؛ "
                "این نوع ورود فعلاً از مسیر HTTP ربات قابل استفاده نیست.",
                path=self.path,
            )
        selected_ids = {id(cookie) for cookie in eligible}
        self._event(
            "login_session_cookies_captured",
            logging.INFO,
            site=self.site,
            cookie_count=len(jar),
            cookie_names=sorted(jar_by_name)[:30],
            # Names only (never values): shows whether the site also set a cookie
            # (e.g. a refresh token) that the HTTP adapter will not have.
            skipped_first_party_cookie_names=sorted(
                {
                    str(cookie.get("name"))
                    for cookie in cookies
                    if id(cookie) not in selected_ids
                    and _cookie_matches(str(cookie.get("domain") or ""), host)
                }
            )[:30],
            http_only_selected=sorted({str(cookie["name"]) for cookie in eligible if cookie.get("httpOnly")})[
                :30
            ],
            selection="same_site_cookie_jar",
        )
        if self.path.methods and self.path.active_method_id:
            completed = [
                option.model_copy(
                    update={
                        "phases": self.path.phases,
                        "logged_in_markers": self.path.logged_in_markers,
                        "user_note": self.path.user_note,
                        "expects_more": False,
                    }
                )
                if option.id == self.path.active_method_id
                else option
                for option in self.path.methods
            ]
            self.path = self.path.model_copy(update={"methods": completed, "expects_more": False})
        claims = getattr(self, "_api_token_claims", None)
        return LoginOutcome(
            "ok",
            "ورود انجام شد.",
            cookie_header="; ".join(jar),
            api_token=str(getattr(self, "_api_token", "") or ""),
            api_token_expires_at=int(getattr(claims, "expires_at", 0) or 0),
            path=self.path,
        )

    def _capture_api_token_request(self, request: Any) -> None:
        """Remember the Bearer JWT of the first request to the site's JSON API.

        Runs synchronously on every browser request, so it only reads headers
        Playwright already has. The token itself is never logged; only the
        account id and expiry from its payload are reported.
        """
        if getattr(self, "_api_token", ""):
            return
        try:
            from ..jwt_token import bearer_token, decode_jwt, is_api_host

            url = str(getattr(request, "url", "") or "")
            host = urlsplit(url).hostname or ""
            if not is_api_host(host, None):
                return
            headers = getattr(request, "headers", None) or {}
            raw = headers.get("authorization") or headers.get("Authorization") or ""
            token = bearer_token(raw)
            claims = decode_jwt(token)
            if not token or claims is None:
                return
            self._api_token = token
            self._api_token_claims = claims
            self._event(
                "login_api_token_captured",
                logging.INFO,
                site=self.site,
                host=host,
                user_id=claims.user_id,
                expires_at=claims.expires_at,
                token_chars=len(token),
            )
        except Exception as exc:  # noqa: BLE001 - capture must never break a login
            self._event(
                "login_api_token_capture_failed",
                logging.DEBUG,
                site=self.site,
                error_type=type(exc).__name__,
            )
