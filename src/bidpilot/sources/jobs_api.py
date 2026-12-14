"""A job board is not a project: one small interface of its own.

A job posting has these plain fields: ``id``, ``title``, ``company``, ``city``,
``url``, ``posted_at`` (when the page has one), ``skills`` (the requirements
text) and ``description`` (the raw text). It is never squeezed into
``Project`` and no bid logic applies to it.

A site adds a folder with ``config.yaml`` and ``jobboard.py``; this module does
the HTTP, link cleanup, blocked-page state and the single gated apply call.
Reading is enabled. Applying is hard-disabled in this build; no configuration
can activate a live application or invoke a site's ``_apply`` method.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
import yaml
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

#: URL query parameters that only track a visit; they never identify a job
TRACKING_PARAMS = (
    "row",
    "pageSize",
    "searchId",
    "score",
    "ReferrerJobPosition",
    "_ref",
    "_t",
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "gclid",
)

UNTRUSTED_TITLE = re.compile(r"^\s*$")


def load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def merge_settings(defaults: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    merged = dict(defaults)
    for key, value in (overrides or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged


def clean_text(value: Any) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text


def canonical_job_url(raw: str, base_url: str) -> str:
    """Absolute job URL without tracking parameters and without a fragment."""
    absolute = urljoin(str(base_url).rstrip("/") + "/", raw.strip())
    parts = urlsplit(absolute)
    query = "&".join(
        chunk for chunk in parts.query.split("&") if chunk and chunk.split("=", 1)[0] not in TRACKING_PARAMS
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def jsonld_objects(html: str) -> list[dict[str, Any]]:
    """Every schema.org object a page embeds as ``application/ld+json``."""
    soup = BeautifulSoup(html or "", "lxml")
    found: list[dict[str, Any]] = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            payload = json.loads(script.string or script.get_text() or "")
        except (TypeError, ValueError):
            continue
        items = payload if isinstance(payload, list) else [payload]
        found.extend(item for item in items if isinstance(item, dict))
    return found


def jsonld_jobposting(html: str) -> dict[str, Any]:
    """The first schema.org JobPosting block, or an empty dict."""
    for item in jsonld_objects(html):
        kind = item.get("@type")
        if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
            return item
    return {}


def text_of(value: Any) -> str:
    """Plain text from an HTML fragment or a plain string."""
    if not value:
        return ""
    return clean_text(BeautifulSoup(str(value), "lxml").get_text(" ", strip=True))


def meta_content(html: str, key: str) -> str:
    soup = BeautifulSoup(html or "", "lxml")
    node = soup.find("meta", attrs={"property": key}) or soup.find("meta", attrs={"name": key})
    return clean_text(node.get("content")) if node is not None else ""


def job_id_from_url(url: str) -> str:
    """The site's own id: last meaningful path segment or the short code."""
    path = urlsplit(url).path.rstrip("/")
    segment = path.rsplit("/", 1)[-1] if path else ""
    return segment or path


@dataclass(frozen=True)
class JobPosting:
    """One real job ad. No project fields, no bid fields."""

    site: str
    external_id: str
    title: str
    company: str = ""
    city: str = ""
    url: str = ""
    posted_at: str = ""
    skills: str = ""
    description: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    def search_text(self) -> str:
        """Only what matching may use: the title and the requirements text."""
        return f"{self.title}\n{self.skills}"


@dataclass(frozen=True)
class ApplyResult:
    ok: bool
    reason: str = ""


class JobBoard:
    """Generic job board: HTTP, list/detail parsing hooks, one gated apply."""

    name: str = "generic"
    config_file: Path = Path("config.yaml")
    default_base_url: str = ""

    def __init__(
        self,
        settings: dict[str, Any] | None = None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = merge_settings(load_yaml(self.config_file), settings or {})
        job_cfg = dict(self.settings.get("job") or {})
        job_cfg["live_apply"] = False
        self.settings["job"] = job_cfg
        if not self.settings.get("base_url") and self.default_base_url:
            self.settings["base_url"] = self.default_base_url
        self._client = client

    # ------------------------------------------------------------- settings
    @property
    def base_url(self) -> str:
        return str(self.settings.get("base_url") or self.default_base_url).rstrip("/")

    def site_config(self) -> dict[str, Any]:
        return self.settings

    def list_path(self) -> str:
        return str((self.settings.get("list") or {}).get("path") or "/jobs")

    def list_url(self, page: int = 1) -> str:
        cfg = self.settings.get("list") or {}
        template = str(cfg.get("page_url_template") or "")
        if page > 1 and template:
            return urljoin(self.base_url + "/", template.format(page=page).lstrip("/"))
        return urljoin(self.base_url + "/", self.list_path().lstrip("/"))

    def timeout(self) -> float:
        return float(self.settings.get("request_timeout_seconds") or 25.0)

    def headers(self) -> dict[str, str]:
        return {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.5",
        }

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                headers=self.headers(),
                timeout=self.timeout(),
                follow_redirects=True,
            )
        return self._client

    async def fetch_html(self, url: str, *, render: bool = False) -> tuple[int, str]:
        """Plain HTTP, or the page after its own JavaScript ran (public, no account)."""
        status, html = 0, ""
        if not render:
            client = await self._http()
            response = await client.get(url)
            status, html = response.status_code, response.text
        else:
            from .rendered_fetch import render_public_html

            wait_ms = int(self.settings.get("render_wait_ms") or 0)
            rendered = await render_public_html(
                url,
                wait_amount=False,
                timeout_s=self.timeout(),
                wait_ms=wait_ms,
                same_site_only=bool(self.settings.get("render_same_site_only", True)),
            )
            if rendered is not None:
                return 200, rendered
            client = await self._http()
            response = await client.get(url)
            status, html = response.status_code, response.text
        return status, html

    # --------------------------------------------------------------- parsing
    def blocked_reason(self, html: str, status: int = 200) -> str:
        """A site's own block/challenge page, as a short state (never bypassed)."""
        cfg = self.settings.get("blocked") or {}
        markers = [str(m) for m in cfg.get("markers") or [] if str(m).strip()]
        if status in {403, 429} and markers:
            return f"http_{status}"
        for marker in markers:
            if marker in html:
                return str(cfg.get("state") or "blocked")
        return ""

    def job_link_pattern(self) -> re.Pattern[str]:
        pattern = str((self.settings.get("list") or {}).get("job_link_regex") or "")
        return re.compile(pattern) if pattern else re.compile(r"^$")

    def parse_list(self, html: str, base_url: str | None = None) -> list[JobPosting]:
        """Generic: one posting per anchor whose href matches the site's regex."""
        base = base_url or self.base_url
        soup = BeautifulSoup(html, "lxml")
        pattern = self.job_link_pattern()
        seen: set[str] = set()
        jobs: list[JobPosting] = []
        for anchor in soup.find_all("a", href=True):
            href = str(anchor.get("href") or "")
            path = urlsplit(href).path
            if not pattern.search(path):
                continue
            url = canonical_job_url(href, base)
            ident = job_id_from_url(url)
            if not ident or ident in seen:
                continue
            seen.add(ident)
            title = clean_text(anchor.get_text(" ", strip=True))
            jobs.append(
                JobPosting(
                    site=self.name,
                    external_id=ident,
                    title=title,
                    url=url,
                )
            )
        return jobs

    def parse_job(self, html: str, url: str) -> JobPosting:
        """Generic fallback; a site with a better structure overrides this."""
        soup = BeautifulSoup(html, "lxml")
        h1 = soup.find("h1")
        og = soup.find("meta", attrs={"property": "og:title"})
        title = clean_text(h1.get_text(" ", strip=True) if h1 else "")
        if not title and og is not None:
            title = clean_text(og.get("content"))
        return JobPosting(
            site=self.name,
            external_id=job_id_from_url(url),
            title=title,
            url=canonical_job_url(url, self.base_url),
            description=clean_text(soup.get_text(" ", strip=True))[:8000],
        )

    # ----------------------------------------------------------------- fetch
    async def fetch_jobs(self, limit: int = 10, *, details: bool = True) -> list[JobPosting]:
        """Read the list, then each job page for company/city/requirements."""
        render_list = bool((self.settings.get("list") or {}).get("render"))
        status, html = await self.fetch_html(self.list_url(), render=render_list)
        reason = self.blocked_reason(html, status)
        if reason:
            log.warning("[JOBS][BLOCKED] site=%s reason=%s", self.name, reason)
            return []
        listed = self.parse_list(html)
        selected = listed[: max(0, int(limit))]
        if not details:
            return selected
        render_detail = bool((self.settings.get("detail") or {}).get("render"))
        result: list[JobPosting] = []
        for item in selected:
            try:
                status, page = await self.fetch_html(item.url, render=render_detail)
                if self.blocked_reason(page, status):
                    result.append(item)
                    continue
                detail = self.parse_job(page, item.url)
                result.append(
                    JobPosting(
                        site=self.name,
                        external_id=item.external_id or detail.external_id,
                        title=detail.title or item.title,
                        company=detail.company or item.company,
                        city=detail.city or item.city,
                        url=item.url,
                        posted_at=detail.posted_at,
                        skills=detail.skills or item.skills,
                        description=detail.description,
                        raw=detail.raw,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - one bad ad must not stop the rest
                log.warning(
                    "[JOBS] site=%s job=%s detail_failed=%s", self.name, item.external_id, type(exc).__name__
                )
                result.append(item)
            await asyncio.sleep(0.2)
        return result

    # ------------------------------------------------------------------ apply
    def live_apply(self) -> bool:
        """Application submission is unavailable; overrides cannot enable it."""
        return False

    async def apply(self, job: JobPosting) -> ApplyResult:
        """Always refuse application attempts without opening a form or sending."""
        return ApplyResult(False, "live_apply_disabled")

    async def _apply(self, job: JobPosting) -> ApplyResult:  # pragma: no cover - gated off
        return ApplyResult(False, "not_implemented")

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


_REGISTRY: dict[str, type[JobBoard]] = {}


def register_job_board(name: str):
    def decorator(cls: type[JobBoard]) -> type[JobBoard]:
        cls.name = name
        _REGISTRY[name] = cls
        return cls

    return decorator


def _load_boards() -> None:
    if _REGISTRY:
        return
    import importlib
    import pkgutil

    for module in pkgutil.iter_modules([str(Path(__file__).parent)]):
        if not module.ispkg or module.name.startswith("_"):
            continue
        try:
            importlib.import_module(f"{__package__}.{module.name}.jobboard")
        except ModuleNotFoundError:
            continue
        except Exception:  # noqa: BLE001 - a broken board must not hide the others
            log.warning("[JOBS] could not load board %s", module.name, exc_info=True)


def available_job_boards() -> list[str]:
    _load_boards()
    return sorted(_REGISTRY)


def get_job_board_class(name: str) -> type[JobBoard]:
    _load_boards()
    key = str(name or "").strip().lower()
    if key not in _REGISTRY:
        raise KeyError(f"Unknown job board {name!r}. Available: {', '.join(sorted(_REGISTRY))}")
    return _REGISTRY[key]


def create_job_board(name: str, settings: dict[str, Any] | None = None, **kwargs: Any) -> JobBoard:
    return get_job_board_class(name)(settings, **kwargs)


__all__ = [
    "TRACKING_PARAMS",
    "ApplyResult",
    "JobBoard",
    "JobPosting",
    "available_job_boards",
    "canonical_job_url",
    "clean_text",
    "create_job_board",
    "get_job_board_class",
    "job_id_from_url",
    "jsonld_jobposting",
    "jsonld_objects",
    "load_yaml",
    "meta_content",
    "merge_settings",
    "register_job_board",
    "text_of",
]
