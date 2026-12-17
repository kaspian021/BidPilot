"""ParsKoders' project lists: the HTML list and the optional RSS feed.

Measured: the list is ``/project/list``; paged lists are
``/project/only-available/<page>``. Project links look like
``/project/<id>#bid-send`` and the id alone is a valid URL, so the fragment is
removed and the bare id is kept as the project's external id.

``/project/rss`` is a cheap alternative list source. It is read only when
``list.use_rss`` is true; the HTML list stays the default.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import urlsplit

from ...models import Project
from ..html_parser import clean_text, find_budget, parse_list_page

#: ``/project/621237`` or ``/project/621237/slug``, with or without a fragment
_PROJECT_ID = re.compile(r"/project/(\d+)(?:[/?#]|$)")
#: a ParsKoders page title that carries the project name before the brand
TITLE_SUFFIX = re.compile(r"\s*[|•\-–—]\s*(?:پارس[\s\u200c]*کدرز|Parscoders).*$", re.IGNORECASE)


def project_id(value: str) -> str:
    """The numeric id from any project URL, with the ``#bid-send`` suffix ignored."""
    match = _PROJECT_ID.search(str(value or ""))
    return match.group(1) if match else ""


def project_url(base_url: str, external_id: str) -> str:
    return f"{str(base_url or '').rstrip('/')}/project/{str(external_id or '').strip()}"


def clean_url(url: str, external_id: str, base_url: str) -> str:
    """The canonical project URL: no fragment, no slug, always this id."""
    ident = project_id(url) or str(external_id or "").strip()
    return project_url(base_url, ident) if ident else str(url or "").strip()


def _fix(projects: list[Project], base_url: str) -> list[Project]:
    fixed: list[Project] = []
    seen: set[str] = set()
    for project in projects:
        ident = str(project.external_id or "").strip()
        if not ident.isdigit():
            ident = project_id(project.url)
        if not ident or ident in seen:
            continue
        seen.add(ident)
        fixed.append(
            project.model_copy(update={"external_id": ident, "url": clean_url(project.url, ident, base_url)})
        )
    return fixed


def normalise_rows(projects: list[Project], base_url: str) -> list[Project]:
    """Fix ids and URLs of projects another parser produced."""
    return _fix(projects, base_url)


def parse_projects(html: str, settings: dict[str, Any], source_name: str, base_url: str) -> list[Project]:
    """Parse one list page with the shared parser, then normalise the ids."""
    return _fix(parse_list_page(html, settings, source_name, base_url), base_url)


def _text(node: ET.Element, name: str) -> str:
    child = node.find(name)
    return clean_text(child.text or "") if child is not None else ""


def parse_rss(xml_text: str, source_name: str, base_url: str) -> list[Project]:
    """Projects from ``/project/rss`` (an empty list when the feed is broken)."""
    try:
        root = ET.fromstring(str(xml_text or "").strip())
    except ET.ParseError:
        return []
    projects: list[Project] = []
    seen: set[str] = set()
    for item in root.iter("item"):
        link = _text(item, "link")
        ident = project_id(link)
        if not ident or ident in seen:
            continue
        title = _text(item, "title")
        if not title:
            continue
        description = _text(item, "description")
        seen.add(ident)
        budget = find_budget(description)
        raw: dict[str, Any] = {"list_source": "rss"}
        published = _text(item, "pubDate")
        if published:
            raw["pub_date"] = published
        projects.append(
            Project(
                source=source_name,
                external_id=ident,
                title=title,
                url=project_url(base_url, ident),
                description=description,
                budget=budget,
                raw=raw,
            )
        )
    return projects


def rss_is_enabled(settings: dict[str, Any]) -> bool:
    listing = dict(settings or {})
    return bool(listing.get("use_rss")) and bool(str(listing.get("rss_url") or "").strip())


def list_path(settings: dict[str, Any]) -> str:
    return str((settings or {}).get("path") or "/project/list")


def page_path(settings: dict[str, Any], page: int) -> str:
    """The site's own paged list path (page 1 uses the plain path)."""
    template = str((settings or {}).get("page_url_template") or "").strip()
    if page <= 1 or not template:
        return list_path(settings)
    return template.format(page=int(page))


def url_host(url: str) -> str:
    return (urlsplit(str(url or "")).hostname or "").casefold()


__all__ = [
    "clean_url",
    "list_path",
    "normalise_rows",
    "page_path",
    "parse_projects",
    "parse_rss",
    "project_id",
    "project_url",
    "rss_is_enabled",
    "TITLE_SUFFIX",
]
