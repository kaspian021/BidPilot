"""Karlancer's public JSON API, as measured on the live site.

These calls need no login for reading::

    GET /api/publics/projects/<code>?logged_in=1
    GET /api/publics/suggest/project/<code>
    POST /api/publics/view

The reply of the first call carries ``data.title``, ``data.description``,
``data.max_budget``, ``data.rate``, ``data.breadcrumbs[]``, ``data.id`` and
``data.url``. Only this package knows that shape; the core sees a ``Project``.
"""

from __future__ import annotations

import logging
from typing import Any

from ...models import Budget, Project
from ..html_parser import clean_text
from .slug import project_code, project_url

log = logging.getLogger(__name__)

#: a sane upper bound: anything above this is not a Toman budget
_MAX_AMOUNT = 100 * 10**9


def _amount(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        digits = "".join(ch for ch in value if ch.isdigit())
        if not digits:
            return None
        value = int(digits)
    if not isinstance(value, (int, float)):
        return None
    amount = int(value)
    if amount <= 0 or amount > _MAX_AMOUNT:
        return None
    return amount


def project_data(payload: Any) -> dict[str, Any] | None:
    """The ``data`` object of a project reply (or the payload itself)."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if isinstance(data, dict):
        return data
    return payload if payload.get("title") or payload.get("max_budget") else None


def budget_from_data(data: dict[str, Any]) -> Budget | None:
    """Employer budget of one project: ``max_budget`` and/or ``rate``."""
    high = _amount(data.get("max_budget"))
    low = _amount(data.get("min_budget"))
    rate = _amount(data.get("rate"))
    if high is None:
        high = rate
    if low is None and high is None:
        return None
    if low is not None and high is not None and low > high:
        low, high = high, low
    evidence = f"api max_budget={data.get('max_budget')!r} rate={data.get('rate')!r}"
    return Budget(min=low, max=high, currency="IRT", source_text=evidence[:200])


def skills_from_data(data: dict[str, Any]) -> list[str]:
    values = data.get("skills") or data.get("tags") or []
    result: list[str] = []
    for item in values:
        if isinstance(item, dict):
            text = item.get("title") or item.get("name") or ""
        else:
            text = item
        cleaned = clean_text(str(text or ""))
        if cleaned:
            result.append(cleaned)
    return result


def apply_project_data(
    project: Project, payload: Any, base_url: str, source_name: str
) -> tuple[Project, dict[str, Any]]:
    """Merge one API reply into a project; return the project and the raw data."""
    data = project_data(payload)
    if data is None:
        return project, {}
    raw = dict(project.raw or {})
    internal_id = data.get("id")
    if internal_id is not None:
        raw["site_id"] = str(internal_id)
    raw["api_source"] = "publics_project"
    breadcrumbs = data.get("breadcrumbs") or []
    if isinstance(breadcrumbs, list) and breadcrumbs:
        raw["breadcrumbs"] = [
            clean_text(str(item.get("title") if isinstance(item, dict) else item)) for item in breadcrumbs[:6]
        ]
    update: dict[str, Any] = {"raw": raw}
    title = clean_text(str(data.get("title") or ""))
    if title:
        update["title"] = title
    description = clean_text(str(data.get("description") or ""))
    if description:
        update["description"] = description
    skills = skills_from_data(data)
    if skills:
        update["skills"] = skills
    budget = budget_from_data(data)
    if budget is not None:
        update["budget"] = budget
        raw["budget_origin"] = "api_max_budget"
    url = str(data.get("url") or "").strip()
    if url:
        update["url"] = url if url.startswith("http") else project_url(base_url, url)
    elif not project.url:
        update["url"] = project_url(base_url, project.external_id)
    log.debug(
        "[KARLANCER][API] source=%s id=%s internal=%r budget_max=%r",
        source_name,
        project.external_id,
        internal_id,
        getattr(budget, "max", None),
    )
    return project.model_copy(update=update), data


def project_code_from_data(data: dict[str, Any], fallback: str = "") -> str:
    """The public code from an API reply, or from a slug."""
    for key in ("code", "project_code", "slug", "url"):
        value = str(data.get(key) or "").strip()
        if value:
            code = project_code(value) if key in {"slug", "url"} else value
            if code:
                return code
    return fallback


def own_bid_codes(payload: Any) -> set[str]:
    """Project codes from ``GET /api/bids/`` (any sane envelope)."""
    rows: list[dict[str, Any]] = []

    def collect(node: Any, depth: int = 0) -> None:
        if depth > 4:
            return
        if isinstance(node, list):
            rows.extend(item for item in node if isinstance(item, dict))
            return
        if isinstance(node, dict):
            for key in ("data", "bids", "items", "results"):
                value = node.get(key)
                if isinstance(value, (list, dict)):
                    collect(value, depth + 1)

    collect(payload)
    codes: set[str] = set()
    for row in rows:
        candidates = [row.get(key) for key in ("project_code", "code", "slug")]
        project = row.get("project")
        if isinstance(project, dict):
            candidates.append(project_code_from_data(project))
        for value in candidates:
            text = str(value or "").strip()
            if not text:
                continue
            codes.add(project_code(text) if "/" in text or "-" in text else text)
            break
    return codes


__all__ = [
    "apply_project_data",
    "budget_from_data",
    "own_bid_codes",
    "project_code_from_data",
    "project_data",
    "skills_from_data",
]
