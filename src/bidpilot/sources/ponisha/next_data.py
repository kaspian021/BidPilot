"""Ponisha's embedded Next.js data: project rows, budget and own bids.

Ponisha is a Next.js app. The server HTML has no amount, and the search page
carries its own dehydrated result. Both live in ``__NEXT_DATA__``; this module
is the only place that knows that shape. Everything here is specific to this
site, so it lives in the site folder.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from ...models import Budget, Project
from ..html_parser import clean_text

log = logging.getLogger(__name__)

#: a project page built by Next.js carries the whole project record as JSON
_NEXT_DATA_RE = re.compile(
    r"<script[^>]*\bid=[\"']__NEXT_DATA__[\"'][^>]*>(.*?)</script>",
    re.I | re.S,
)
#: a whole Toman budget; anything above this is a page counter, not money
_MAX_AMOUNT = 100 * 10**9

#: account id keys inside the site's own JSON
_USER_ID_KEYS = ("user_id", "userId", "id")
_USER_ID_CONTAINERS = ("data", "result", "user", "me", "profile", "account", "user_info")
_USER_QUERY_NAMES = frozenset(
    {"me", "user", "profile", "my-profile", "account", "current-user", "user-info"}
)
_USER_MARKERS = frozenset({"username", "resume", "account_type", "mobile", "email"})


def next_data_queries(html: str) -> list[dict[str, Any]]:
    """``props.pageProps.dehydratedState.queries`` of the page's embedded data."""
    match = _NEXT_DATA_RE.search(html or "")
    if not match:
        return []
    try:
        payload = json.loads(match.group(1))
    except ValueError:
        return []
    if not isinstance(payload, dict):
        return []
    page_props = (payload.get("props") or {}).get("pageProps") or {}
    dehydrated = page_props.get("dehydratedState") or {}
    queries = dehydrated.get("queries") or []
    if not isinstance(queries, list):
        return []
    return [query for query in queries if isinstance(query, dict)]


def _amount(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        digits = re.sub(r"[^\d]", "", value)
        if not digits:
            return None
        value = int(digits)
    if not isinstance(value, (int, float)):
        return None
    amount = int(value)
    if amount <= 0 or amount > _MAX_AMOUNT:
        return None
    return amount


def _project_entry(
    queries: list[dict[str, Any]], external_id: str | None
) -> dict[str, Any] | None:
    wanted = str(external_id or "").strip()
    matched_by_key: list[dict[str, Any]] = []
    with_amounts: list[dict[str, Any]] = []
    for query in queries:
        state = query.get("state") or {}
        data = state.get("data") if isinstance(state, dict) else None
        if not isinstance(data, dict):
            continue
        if "amount_min" not in data and "amount_max" not in data:
            continue
        with_amounts.append(data)
        if wanted and str(data.get("id", data.get("project_id"))) == wanted:
            return data
        query_key = query.get("queryKey")
        if wanted and isinstance(query_key, (list, tuple)):
            if any(str(part) == wanted for part in query_key):
                matched_by_key.append(data)
    if matched_by_key:
        return matched_by_key[0]
    if not wanted and len(with_amounts) == 1:
        return with_amounts[0]
    return None


def next_data_budget(html: str, external_id: str | None = None) -> Budget | None:
    """Employer budget from the page's embedded JSON, for this project only."""
    entry = _project_entry(next_data_queries(html), external_id)
    if entry is None:
        return None
    low = _amount(entry.get("amount_min"))
    high = _amount(entry.get("amount_max"))
    if low is None and high is None:
        return None
    if low is not None and high is not None and low > high:
        low, high = high, low
    evidence = (
        f"next_data amount_min={entry.get('amount_min')!r} amount_max={entry.get('amount_max')!r}"
    )
    return Budget(min=low, max=high, currency="IRT", source_text=evidence[:200])


def _search_rows(data: Any, depth: int = 0) -> list[dict[str, Any]]:
    if depth > 3 or not isinstance(data, dict):
        return []
    rows = data.get("data")
    if isinstance(rows, list) and rows and all(isinstance(row, dict) for row in rows):
        return rows
    for value in data.values():
        found = _search_rows(value, depth + 1)
        if found:
            return found
    return []


def next_data_search_items(html: str) -> list[dict[str, Any]]:
    """Project rows of the site's own dehydrated search response."""
    for query in next_data_queries(html):
        key = query.get("queryKey")
        if not (isinstance(key, (list, tuple)) and key and str(key[0]) == "search"):
            continue
        state = query.get("state") or {}
        rows = _search_rows(state.get("data") if isinstance(state, dict) else None)
        if rows:
            return rows
    return []


def list_item_budget(item: dict[str, Any]) -> Budget | None:
    low = _amount(item.get("amount_min"))
    high = _amount(item.get("amount_max"))
    if low is None and high is None:
        return None
    if low is not None and high is not None and low > high:
        low, high = high, low
    evidence = (
        f"next_data_list amount_min={item.get('amount_min')!r} "
        f"amount_max={item.get('amount_max')!r}"
    )
    return Budget(min=low, max=high, currency="IRT", source_text=evidence[:200])


def list_item_bids_count(item: dict[str, Any]) -> int | None:
    value = item.get("project_bids_count")
    if isinstance(value, bool) or value is None:
        return None
    try:
        return max(0, int(str(value).strip()))
    except (TypeError, ValueError):
        return None


def already_bid_project_ids(payload: Any) -> set[str]:
    """Project ids from a ``/users/me/bids`` reply (any sane envelope)."""
    rows: list[Any] = []

    def collect(node: Any, depth: int = 0) -> None:
        if depth > 4:
            return
        if isinstance(node, list):
            rows.extend(item for item in node if isinstance(item, dict))
            return
        if isinstance(node, dict):
            inner = node.get("data")
            if isinstance(inner, (list, dict)):
                collect(inner, depth + 1)
            for key in ("bids", "items", "results"):
                value = node.get(key)
                if isinstance(value, (list, dict)):
                    collect(value, depth + 1)

    collect(payload)
    ids: set[str] = set()
    for row in rows:
        candidates: list[Any] = [row.get("project_id"), row.get("projectId")]
        project = row.get("project")
        if isinstance(project, dict):
            candidates.append(project.get("id"))
        for value in candidates:
            text = str(value).strip() if value is not None else ""
            if text.isdigit():
                ids.add(text)
                break
    return ids


def apply_list_item(project: Project, item: dict[str, Any], source_name: str) -> None:
    """Merge one search row into its parsed card (budget, bids, missing text)."""
    raw = dict(project.raw or {})
    raw["amount_min"] = item.get("amount_min")
    raw["amount_max"] = item.get("amount_max")
    count = list_item_bids_count(item)
    if count is not None:
        raw["project_bids_count"] = count
    raw["list_source"] = "next_data_search"
    project.raw = raw
    if project.budget is None or not project.budget.is_known:
        budget = list_item_budget(item)
        if budget is not None:
            project.budget = budget
            project.raw["budget_origin"] = "next_data_list"
    if not project.skills:
        skills = [
            clean_text(str(skill.get("title") or ""))
            for skill in (item.get("skills") or [])
            if isinstance(skill, dict)
        ]
        project.skills = [skill for skill in skills if skill]
    if not project.description:
        project.description = clean_text(str(item.get("description") or ""))
    log.debug(
        "[PARSER][LIST-ITEM] source=%s id=%s amount_min=%r amount_max=%r bids=%r",
        source_name,
        project.external_id,
        item.get("amount_min"),
        item.get("amount_max"),
        raw.get("project_bids_count"),
    )


def project_from_list_item(
    item: dict[str, Any], source_name: str, base_url: str
) -> Project | None:
    """Build a project from one embedded search row (used when no card parsed)."""
    external_id = str(item.get("id") or "").strip()
    title = clean_text(str(item.get("title") or ""))
    if not external_id.isdigit() or not title:
        return None
    slug = str(item.get("slug") or "").strip()
    url = f"{base_url.rstrip('/')}/project/{external_id}" + (f"/{slug}" if slug else "")
    project = Project(
        source=source_name,
        external_id=external_id,
        title=title,
        url=url,
        description=clean_text(str(item.get("description") or "")),
        skills=[
            clean_text(str(skill.get("title") or ""))
            for skill in (item.get("skills") or [])
            if isinstance(skill, dict) and skill.get("title")
        ],
    )
    apply_list_item(project, item, source_name)
    return project


# --------------------------------------------------------------- account id
def _as_user_id(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value.isdigit():
            return None
        value = int(value)
    if not isinstance(value, int) or value <= 0 or value >= 10**10:
        return None
    return value


def _user_id_in(mapping: dict[str, Any], depth: int = 0) -> int | None:
    for key in _USER_ID_KEYS:
        user_id = _as_user_id(mapping.get(key))
        if user_id is not None:
            return user_id
    if depth >= 3:
        return None
    for key in _USER_ID_CONTAINERS:
        child = mapping.get(key)
        if isinstance(child, dict):
            user_id = _user_id_in(child, depth + 1)
            if user_id is not None:
                return user_id
    return None


def user_id_from_html(html: str) -> int | None:
    """The account id from a logged-in page's embedded data (only the account)."""
    for query in next_data_queries(html):
        state = query.get("state") or {}
        data = state.get("data") if isinstance(state, dict) else None
        if not isinstance(data, dict):
            continue
        query_key = query.get("queryKey")
        name = str(query_key[0]).casefold() if isinstance(query_key, (list, tuple)) and query_key else ""
        is_account = name in _USER_QUERY_NAMES or bool(_USER_MARKERS & {str(k) for k in data})
        if not is_account:
            continue
        user_id = _user_id_in(data)
        if user_id is not None:
            return user_id
    return None


__all__ = [
    "already_bid_project_ids",
    "apply_list_item",
    "list_item_bids_count",
    "list_item_budget",
    "next_data_budget",
    "next_data_queries",
    "next_data_search_items",
    "project_from_list_item",
    "user_id_from_html",
]
