"""Signed-in or signed-out evidence on a ParsKoders page.

Measured: the header shows the account name and a «داشبورد» link when signed
in; a signed-out page shows «ورود». The rule is a whole control, never a
substring of the body, so a project text that mentions «ورود» cannot fake a
login.
"""

from __future__ import annotations

import re
from typing import Any

from bs4 import BeautifulSoup, Tag

from ..html_parser import clean_text

#: controls shown only to a signed-in account (falls back to config.yaml)
DEFAULT_LOGGED_IN = ("خروج از حساب", "داشبورد", "پروفایل من", "پنل کاربری")
#: paths only a signed-in account follows
DEFAULT_ACCOUNT_PATHS = ("/coder/", "/dashboard", "/panel")
#: the signed-out control
DEFAULT_LOGGED_OUT = ("ورود", "ورود / ثبت‌نام", "ورود به حساب")
DEFAULT_LOGOUT_PATHS = ("/logout", "/signout", "/users/logout")

_DATA_TAGS = ("script", "style", "noscript", "template", "svg")
_NAV_SELECTOR = "header, nav, [role='banner'], [role='navigation']"
_CONTROL_SELECTOR = "a, button, [role='button']"


def _normalise(value: str) -> str:
    text = clean_text(value or "").replace("\u200c", "").replace("ي", "ی").replace("ك", "ک")
    return re.sub(r"\s+", "", text).casefold()


def _label(node: Tag) -> str:
    values = [node.get_text(" ", strip=True), node.get("aria-label"), node.get("title")]
    return clean_text(" ".join(str(value) for value in values if value))


def _controls(soup: BeautifulSoup) -> list[Tag]:
    regions = soup.select(_NAV_SELECTOR)
    found: list[Tag] = []
    for region in regions:
        found.extend(region.select(_CONTROL_SELECTOR))
    return found or soup.select(_CONTROL_SELECTOR)


def _has_exact(nodes: list[Tag], wanted: str) -> bool:
    target = _normalise(wanted)
    return any(_normalise(_label(node)) == target for node in nodes)


def _account_path(nodes: list[Tag], paths: list[str]) -> str:
    for node in nodes:
        href = str(node.get("href") or "").strip().casefold()
        if not href:
            continue
        path = href.split("?", 1)[0]
        if any(needle in path for needle in paths):
            return path[:60]
    return ""


def _as_list(value: Any) -> list[str]:
    """Config lists may arrive as one plain string — never iterate its chars."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value]
    return [str(value)]


def session_state(html: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return ``{"state": "logged_in" | "logged_out" | "unknown", "evidence"}``."""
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

    markers = [
        str(item)
        for item in _as_list(auth.get("logged_in_markers") or DEFAULT_LOGGED_IN)
        if str(item).strip()
    ]
    account_paths = [
        str(item).strip().casefold()
        for item in _as_list(auth.get("account_paths") or DEFAULT_ACCOUNT_PATHS)
        if str(item).strip()
    ]
    logout_paths = [
        str(item).strip().casefold().rstrip("/")
        for item in _as_list(auth.get("logout_paths") or DEFAULT_LOGOUT_PATHS)
        if str(item).strip()
    ]
    guest = [
        str(item)
        for item in _as_list(auth.get("logged_out_markers") or DEFAULT_LOGGED_OUT)
        if str(item).strip()
    ]

    account = ""
    for marker in markers:
        if _has_exact(controls, marker):
            account = f"control:{marker}"
            break
    if not account:
        path = _account_path(controls, account_paths)
        if path:
            account = f"account_link:{path}"

    for node in controls:
        href = str(node.get("href") or "").strip().casefold().split("?", 1)[0].rstrip("/")
        if href and any(href == item or href.endswith(item) for item in logout_paths):
            account = f"logout_link:{href[:60]}"
            break

    if account:
        return {"state": "logged_in", "evidence": account}
    for marker in guest:
        if _has_exact(controls, marker):
            return {"state": "logged_out", "evidence": f"control:{marker}"}
    return result


__all__ = ["DEFAULT_ACCOUNT_PATHS", "DEFAULT_LOGGED_IN", "DEFAULT_LOGGED_OUT", "session_state"]
