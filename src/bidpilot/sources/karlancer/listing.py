"""Karlancer's search page (``/search``) when no card selector matches.

The site is an Angular app. A category page is ``/jobs/<slug>`` and every
project links to ``/projects/<slug>``; the title is the link's own text. This
fallback builds one project per such link, so a listing keeps working when the
CSS classes change. Card selectors still live in ``config.yaml`` and win when
they match.

Budget, description and skills are not read here: the public project API gives
them for the exact project (see ``api.py``), which keeps them scoped to one
project instead of a neighbour's text.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from ...models import Project
from ..html_parser import clean_text
from .slug import is_project_code, project_code, project_url, slug_from_url

#: link texts that are navigation, not a project
_MENU_WORDS = {"پروژه‌ها", "پروژه ها", "همه پروژه‌ها", "همه پروژه ها", "مشاهده همه", "بیشتر", "projects"}


def projects_from_links(html: str, base_url: str, source_name: str, limit: int = 60) -> list[Project]:
    """Projects from the page's own ``/projects/<slug>`` links, deduplicated."""
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    host = (urlsplit(base_url).hostname or "").casefold()
    seen: set[str] = set()
    projects: list[Project] = []
    for anchor in soup.select("a[href]"):
        href = str(anchor.get("href") or "").strip()
        if not href:
            continue
        absolute = urljoin(base_url.rstrip("/") + "/", href)
        parsed = urlsplit(absolute)
        if host and (parsed.hostname or "").casefold() != host:
            continue
        if "/projects/" not in parsed.path:
            continue
        slug = slug_from_url(parsed.path)
        code = project_code(slug)
        if not slug or not is_project_code(code) or slug in seen:
            continue
        title = clean_text(
            anchor.get_text(" ", strip=True)
            or str(anchor.get("aria-label") or "")
            or str(anchor.get("title") or "")
        )
        if len(title) < 6 or title in _MENU_WORDS:
            continue
        seen.add(slug)
        projects.append(
            Project(
                source=source_name,
                external_id=code,
                title=title,
                url=project_url(base_url, slug),
                raw={"list_source": "links", "project_slug": slug},
            )
        )
        if len(projects) >= limit:
            break
    return projects


def merge_search_json(
    projects: list[Project], payload: Any, base_url: str, source_name: str
) -> list[Project]:
    """Merge a JSON search reply (``data[]``) into the parsed list when present."""
    from .api import apply_project_data

    if not isinstance(payload, dict):
        return projects
    rows = payload.get("data")
    if not isinstance(rows, list):
        return projects
    by_code = {str(project.external_id): project for project in projects}
    for row in rows:
        if not isinstance(row, dict):
            continue
        slug = str(row.get("slug") or row.get("url") or "").strip()
        slug = slug_from_url(slug) if slug else ""
        code = project_code(slug)
        if not code:
            continue
        existing = by_code.get(code)
        if existing is None:
            existing = Project(
                source=source_name,
                external_id=code,
                title=clean_text(str(row.get("title") or "")),
                url=project_url(base_url, slug),
                raw={"project_slug": slug},
            )
            projects.append(existing)
            by_code[code] = existing
        merged, _ = apply_project_data(existing, row, base_url, source_name)
        by_code[code] = merged
        projects[projects.index(existing)] = merged
    return projects


__all__ = ["merge_search_json", "projects_from_links"]
