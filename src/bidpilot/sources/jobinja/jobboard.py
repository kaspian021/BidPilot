"""Jobinja: cards carry title/company/city; the page keeps «مهارت‌های مورد نیاز»."""

from __future__ import annotations

import re
from pathlib import Path

from bs4 import BeautifulSoup

from ..jobs_api import (
    JobBoard,
    JobPosting,
    canonical_job_url,
    clean_text,
    meta_content,
    register_job_board,
)

_POSTED = re.compile(r"(امروز|دیروز|(?:[۰-۹0-9]+)\s*(?:روز|ساعت|هفته|ماه)\s*پیش)")
_CITIES = (
    "تهران",
    "مشهد",
    "اصفهان",
    "شیراز",
    "تبریز",
    "کرج",
    "قم",
    "اهواز",
    "رشت",
    "یزد",
    "کیش",
    "اراک",
    "کرمان",
    "همدان",
    "ساری",
    "بندرعباس",
)


def _plain(html: str) -> str:
    return clean_text(BeautifulSoup(html or "", "lxml").get_text(" ", strip=True))


def jobinja_code(url: str) -> str:
    """The short code after /jobs/ (works for /companies/<co>/jobs/<code>/<slug> too)."""
    segments = [s for s in url.split("?", 1)[0].split("/") if s]
    for index, segment in enumerate(segments):
        if segment == "jobs" and index + 1 < len(segments):
            return segments[index + 1]
    return segments[-1] if segments else ""


@register_job_board("jobinja")
class JobinjaBoard(JobBoard):
    name = "jobinja"
    config_file = Path(__file__).with_name("config.yaml")
    default_base_url = "https://jobinja.ir"

    def parse_list(self, html: str, base_url: str | None = None) -> list[JobPosting]:
        base = base_url or self.base_url
        soup = BeautifulSoup(html or "", "lxml")
        pattern = self.job_link_pattern()
        seen: set[str] = set()
        jobs: list[JobPosting] = []
        for anchor in soup.find_all("a", href=True):
            href = str(anchor.get("href") or "")
            if not pattern.search(href):
                continue
            url = canonical_job_url(href, base)
            if "/jobs/applied" in url or jobinja_code(url) in {"", "applied"}:
                continue
            node = anchor
            card_text = ""
            for _ in range(3):
                if node.parent is None:
                    break
                node = node.parent
                text = clean_text(node.get_text(" | ", strip=True))
                if text.count("|") >= 2:
                    card_text = text
                    break
            parts = [clean_text(p) for p in card_text.split("|") if clean_text(p)]
            ident = jobinja_code(url)
            if not ident or ident in seen:
                continue
            seen.add(ident)
            posted = ""
            title = clean_text(anchor.get_text(" ", strip=True))
            company = ""
            city = ""
            if parts:
                title = title or parts[0]
                for part in parts:
                    if _POSTED.search(part):
                        posted = part
                    elif part in _CITIES or any(part.startswith(c + "،") for c in _CITIES):
                        city = part
                if len(parts) > 1:
                    company = parts[2] if len(parts) > 2 else parts[1]
            jobs.append(
                JobPosting(
                    site=self.name,
                    external_id=ident,
                    title=title,
                    company=company,
                    city=city,
                    url=url,
                    posted_at=posted,
                )
            )
        return jobs

    def parse_job(self, html: str, url: str) -> JobPosting:
        soup = BeautifulSoup(html or "", "lxml")
        h1 = clean_text(soup.find("h1").get_text(" ", strip=True)) if soup.find("h1") else ""
        og_title = meta_content(html, "og:title").removesuffix("| جابینجا").strip()
        title = h1 or og_title
        if title.startswith("استخدام "):
            title = title[len("استخدام ") :].strip()
        company = ""
        if og_title.startswith("استخدام ") and " در " in og_title:
            company = clean_text(og_title.split(" در ", 1)[1])
        body = _plain(html)
        city = next((c for c in _CITIES if re.search(rf"(?<!\w){c}(?!\w)", body[:2500])), "")
        posted_match = _POSTED.search(body[:2500])
        skills = ""
        for marker in ("مهارت‌های مورد نیاز:", "مهارت‌های مورد نیاز"):
            index = body.find(marker)
            if index >= 0:
                skills = body[index : index + 4000]
                break
        return JobPosting(
            site=self.name,
            external_id=jobinja_code(url),
            title=title,
            company=company,
            city=city,
            url=canonical_job_url(url, self.base_url),
            posted_at=posted_match.group(0) if posted_match else "",
            skills=skills or body[:4000],
            description=body[:8000],
            raw={"og_title": og_title},
        )
