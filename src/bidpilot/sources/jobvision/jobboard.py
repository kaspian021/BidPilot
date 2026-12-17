"""JobVision: schema.org JobPosting for the detail, cards for the list."""

from __future__ import annotations

import re
from pathlib import Path

from ..jobs_api import (
    JobBoard,
    JobPosting,
    canonical_job_url,
    clean_text,
    jsonld_jobposting,
    register_job_board,
    text_of,
)

_ID = re.compile(r"/jobs/(\d+)/")


def jobvision_id(url: str) -> str:
    """The site's numeric job id (the slug is only decoration)."""
    match = _ID.search(url)
    return match.group(1) if match else ""


def _skills_slice(text: str) -> str:
    for marker in ("شرایط احراز شغل", "شاخص های کلیدی", "مهارت‌ها و تجربه‌های مزیت‌دار"):
        index = text.find(marker)
        if index >= 0:
            return text[index : index + 4000]
    return text[:4000]


@register_job_board("jobvision")
class JobvisionBoard(JobBoard):
    name = "jobvision"
    config_file = Path(__file__).with_name("config.yaml")
    default_base_url = "https://jobvision.ir"

    def parse_job(self, html: str, url: str) -> JobPosting:
        posting = jsonld_jobposting(html)
        title = clean_text(posting.get("title"))
        company = ""
        organization = posting.get("hiringOrganization")
        if isinstance(organization, dict):
            company = clean_text(organization.get("name"))
        city = ""
        location = posting.get("jobLocation")
        if isinstance(location, dict):
            address = location.get("address")
            if isinstance(address, dict):
                city = clean_text(address.get("addressLocality") or address.get("addressRegion"))
            elif address:
                city = clean_text(address)
        description = text_of(posting.get("description"))
        if not title:
            from bs4 import BeautifulSoup

            h1 = BeautifulSoup(html, "lxml").find("h1")
            title = clean_text(h1.get_text(" ", strip=True) if h1 else "")
        return JobPosting(
            site=self.name,
            external_id=jobvision_id(url),
            title=title,
            company=company,
            city=city,
            url=canonical_job_url(url, self.base_url),
            posted_at=clean_text(posting.get("datePosted")),
            skills=_skills_slice(description),
            description=description,
            raw={"jobposting": bool(posting)},
        )

    def parse_list(self, html: str, base_url: str | None = None) -> list[JobPosting]:
        jobs = super().parse_list(html, base_url)
        # the anchor text starts with the title and holds the card's own details
        return [
            JobPosting(
                site=job.site,
                external_id=jobvision_id(job.url),
                title=clean_text(job.title.split("|", 1)[0]).removeprefix("فوری ").strip(),
                city="",
                url=job.url,
            )
            for job in jobs
        ]
