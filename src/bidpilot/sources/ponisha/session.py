"""Signed-in or signed-out evidence on a Ponisha page.

A project page is public. Logged out, it still shows the «ارسال پیشنهاد» button
and the countdown, so the trigger alone proves nothing. This module looks at
the account controls instead:

* a control whose own text is exactly a logged-in marker (e.g. «خروج») or a
  link to a logout path — searched in the page header/nav only;
* the «ورود» + «ثبت‌نام» pair of the guest header;
* a password input;
* a link to a login path.

The rule is a whole control, never a substring of body text. A real guest page
(fetched 2026-12-13, 208,234 chars) contains «خروج» twice — both inside the
word «خروجی» in the description of another project, once in the visible
«آخرین پروژه های» block and once in the ``__NEXT_DATA__`` payload. A substring
search called that page signed in and sent the bot into a modal that only an
account can open. Script/style payloads are therefore removed before any
search, and text must match a control label exactly.

The state is ``unknown`` when none of these is clear, so a page change never
turns into a wrong "log in" refusal.
"""

from __future__ import annotations

import re
from typing import Any

from bs4 import BeautifulSoup, Tag

from ..html_parser import clean_text

#: shown only to a signed-in user (falls back to ``config.yaml``)
DEFAULT_LOGGED_IN = ("خروج از حساب", "خروج", "ویرایش پروفایل", "پروفایل من")
#: the guest header pair
GUEST_LOGIN_LABELS = ("ورود", "ثبت‌نام")
#: paths that only a guest follows
DEFAULT_LOGIN_PATHS = ("/users/login", "/login", "/signin", "/register", "/signup")
#: hrefs of a real logout control
DEFAULT_LOGOUT_PATHS = ("/logout", "/signout", "/sign-out", "/users/logout")

#: elements whose text is page data, never a control
_DATA_TAGS = ("script", "style", "noscript", "template", "svg")
#: region that holds the account controls
_NAV_SELECTOR = "header, nav, [role='banner'], [role='navigation']"
#: elements that can be an account control
_CONTROL_SELECTOR = "a, button, [role='button'], input[type='button'], input[type='submit']"


def _normalized(value: str) -> str:
    """Compare labels by their letters: no ZWNJ, no Arabic yeh/kaf, no spaces."""
    text = clean_text(value or "")
    text = text.replace("\u200c", "").replace("ي", "ی").replace("ك", "ک")
    return re.sub(r"\s+", "", text).casefold()


def _control_label(node: Tag) -> str:
    values = [
        node.get_text(" ", strip=True),
        node.get("aria-label"),
        node.get("title"),
        node.get("value"),
    ]
    return clean_text(" ".join(str(value) for value in values if value))


def _controls(soup: BeautifulSoup) -> list[Tag]:
    """Account-bearing controls: the header/nav ones when the page has a nav."""
    regions = soup.select(_NAV_SELECTOR)
    found: list[Tag] = []
    for region in regions:
        found.extend(region.select(_CONTROL_SELECTOR))
    return found or soup.select(_CONTROL_SELECTOR)


def _has_exact_label(nodes: list[Tag], wanted: str) -> Tag | None:
    target = _normalized(wanted)
    for node in nodes:
        if _normalized(_control_label(node)) == target:
            return node
    return None


def _as_list(value: Any) -> list[str]:
    """Config may hold one path as a plain string (``login_path: "/login"``).

    Iterating that string would yield its characters — ``"/"`` alone then
    "matches" every link on the page. Always normalise to a list first.
    """
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value]
    return [str(value)]


def _logout_href(nodes: list[Tag], paths: list[str]) -> str:
    for node in nodes:
        href = str(node.get("href") or "").strip().casefold()
        if not href:
            continue
        path = href.split("?", 1)[0].rstrip("/")
        for needle in paths:
            if path == needle or path.endswith(needle):
                return href[:60]
    return ""


def session_state(html: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return ``{"state", "evidence"}`` for one project page."""
    auth = dict(settings or {})
    if isinstance(auth.get("auth"), dict):  # a full settings dict was passed
        auth = dict(auth["auth"])
    result: dict[str, Any] = {"state": "unknown", "evidence": ""}
    if not html:
        return result

    soup = BeautifulSoup(html, "lxml")
    for tag in soup.find_all(_DATA_TAGS):
        tag.decompose()
    controls = _controls(soup)

    markers = [str(m) for m in _as_list(auth.get("logged_in_markers") or DEFAULT_LOGGED_IN) if str(m).strip()]
    logout_paths = [
        str(p).strip().casefold().rstrip("/")
        for p in _as_list(auth.get("logout_paths") or DEFAULT_LOGOUT_PATHS)
        if str(p).strip()
    ]

    account = ""
    for marker in markers:
        if _has_exact_label(controls, marker) is not None:
            account = f"control:{marker}"
            break
    if not account:
        href = _logout_href(controls, logout_paths)
        if href:
            account = f"logout_link:{href}"
    if not account:
        # An account dropdown may be rendered into <body>, outside
        # <header>/<nav> — scan the whole document for logout hrefs. They are
        # matched by PATH, never by text, so «خروجی» in a description cannot
        # fire here; a guest page never links /users/logout anyway.
        href = _logout_href(soup.find_all("a", href=True), logout_paths)
        if href:
            account = f"logout_link:{href}"

    guest_pair = all(_has_exact_label(controls, label) is not None for label in GUEST_LOGIN_LABELS)

    # The guest header pair wins: a page that offers «ورود» and «ثبت‌نام» is the
    # signed-out view, whatever else the markup contains.
    if guest_pair:
        evidence = f"guest_header_pair_over:{account}" if account else "guest_header_pair"
        return {"state": "logged_out", "evidence": evidence}
    if account:
        return {"state": "logged_in", "evidence": account}

    if soup.select_one('input[type="password"]'):
        return {"state": "logged_out", "evidence": "password_input"}

    paths = [
        str(p).strip().casefold()
        for p in _as_list(auth.get("login_paths") or auth.get("login_path") or DEFAULT_LOGIN_PATHS)
        if str(p).strip()
    ]
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip().casefold()
        if href and any(path in href.split("?", 1)[0] for path in paths):
            return {"state": "logged_out", "evidence": f"login_link:{href[:60]}"}

    return result


__all__ = ["DEFAULT_LOGGED_IN", "DEFAULT_LOGOUT_PATHS", "GUEST_LOGIN_LABELS", "session_state"]
