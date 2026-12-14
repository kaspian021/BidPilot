"""E-estekhdam: the detail title lives in og:title and the company in the meta text."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from ..jobs_api import (
    JobBoard,
    JobPosting,
    canonical_job_url,
    clean_text,
    meta_content,
    register_job_board,
)


def _plain(html: str) -> str:
    return clean_text(BeautifulSoup(html or "", "lxml").get_text(" ", strip=True))


def eestekhdam_code(url: str) -> str:
    """The short code in /<code>-<slug>."""
    segment = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    return segment.split("-", 1)[0] if "-" in segment else segment


@register_job_board("eestekhdam")
class EestekhdamBoard(JobBoard):
    name = "eestekhdam"
    config_file = Path(__file__).with_name("config.yaml")
    default_base_url = "https://www.e-estekhdam.com"

    def parse_list(self, html: str, base_url: str | None = None) -> list[JobPosting]:
        jobs = super().parse_list(html, base_url)
        soup = BeautifulSoup(html or "", "lxml")
        by_href = {}
        for anchor in soup.find_all("a", href=True):
            href = str(anchor.get("href") or "")
            by_href[canonical_job_url(href, base_url or self.base_url)] = anchor
        result: list[JobPosting] = []
        for job in jobs:
            anchor = by_href.get(job.url)
            card = clean_text(anchor.get_text(" | ", strip=True)) if anchor is not None else job.title
            parts = [clean_text(p) for p in card.split("|") if clean_text(p)]
            title = parts[0] if parts else job.title
            company = parts[1] if len(parts) > 1 else ""
            city = ""
            for part in parts:
                if part in {"تهران", "اصفهان", "مشهد", "شیراز", "تبریز", "کرج", "قم"}:
                    city = part
                    break
            result.append(
                JobPosting(
                    site=job.site,
                    external_id=eestekhdam_code(job.url),
                    title=title,
                    company=company,
                    city=city,
                    url=job.url,
                )
            )
        return result

    def parse_job(self, html: str, url: str) -> JobPosting:
        og_title = meta_content(html, "og:title")
        description = meta_content(html, "description") or meta_content(html, "og:description")
        body = _plain(html)
        title = og_title
        if title.startswith("استخدام "):
            title = title[len("استخدام ") :].strip()
        company = ""
        if " در " in description:
            company = clean_text(description.split(" در ", 1)[0])
            if company and f" در {company}" in title:
                title = title.split(f" در {company}", 1)[0]
        city = ""
        tail = description.split(" در ", 1)[1] if " در " in description else ""
        city = clean_text(tail.split("(", 1)[0].split(",", 1)[0])
        skills = body
        if "شرایط احراز" in body:
            skills = body[body.find("شرایط احراز") :][:4000]
        return JobPosting(
            site=self.name,
            external_id=eestekhdam_code(url),
            title=clean_text(title),
            company=company,
            city=city,
            url=canonical_job_url(url, self.base_url),
            posted_at="",
            skills=skills,
            description=body[:8000],
            raw={"title_tag": og_title},
        )
