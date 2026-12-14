"""ParsKoders' detail page shape.

``/project/<id>`` redirects to ``/project/<id>/<slug>``; both are read the same
way. The project name is the HTML page title, which usually ends with the site
brand — that brand part is removed here.
"""

from __future__ import annotations

import re

from bs4 import BeautifulSoup

from ..html_parser import clean_text
from .listing import TITLE_SUFFIX

#: parts a page title may carry around the project name
_LEADING = re.compile(r"^\s*(?:پروژه|project)\s*[:\-–—]?\s*", re.IGNORECASE)


def page_title(html: str) -> str:
    """The project name from ``<title>`` (empty when there is no title)."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "lxml")
    if soup.title is None:
        return ""
    text = clean_text(soup.title.get_text(" ", strip=True))
    text = TITLE_SUFFIX.sub("", text)
    text = _LEADING.sub("", text)
    return text.strip(" :،,؛;|-–—")


def clean_title(title: str) -> str:
    """Remove the site brand and a «پروژه» prefix from a project name."""
    text = TITLE_SUFFIX.sub("", clean_text(title or ""))
    return _LEADING.sub("", text).strip(" :،,؛;|-–—")


__all__ = ["clean_title", "page_title"]
