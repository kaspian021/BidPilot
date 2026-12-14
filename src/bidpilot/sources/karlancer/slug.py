"""Karlancer project references: the slug and the code inside it.

A Karlancer project URL is ``https://www.karlancer.com/projects/<slug>``. The
slug ends with the project's public code, which is the last dash-separated
segment, for example::

    /projects/قالب-فروشگاهی-باکالا-376r3r9nm894  ->  376r3r9nm894

The numeric internal id (for example ``347996``) comes only from the JSON API
and is never derived from the slug.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

#: the public code at the end of a slug: letters and digits, long enough
_CODE = re.compile(r"^(?=.*\d)[a-z0-9]{6,}$", re.IGNORECASE)


def slug_from_url(value: str) -> str:
    """The last path segment of a project URL (or the value itself)."""
    text = str(value or "").strip()
    parsed = urlsplit(text)
    path = parsed.path if parsed.scheme or parsed.netloc else text
    path = path.split("?", 1)[0].split("#", 1)[0].strip("/")
    if path.startswith("projects/"):
        path = path[len("projects/") :]
    return path.rsplit("/", 1)[-1] if path else ""


def project_code(value: str) -> str:
    """The project code: the last dash-separated segment of the slug."""
    slug = slug_from_url(value)
    if not slug:
        return ""
    last = slug.rsplit("-", 1)[-1].strip()
    return last


def is_project_code(value: str) -> bool:
    return bool(_CODE.match(str(value or "").strip()))


def project_url(base_url: str, slug: str) -> str:
    return f"{str(base_url or '').rstrip('/')}/projects/{str(slug or '').strip().strip('/')}"


__all__ = ["is_project_code", "project_code", "project_url", "slug_from_url"]
