"""User-facing "add a site" requests: parsing, AI/scenario assessment, admin report.

Users can only *ask* for a site. The assessment here never makes a site usable;
it only produces a report that the admin sees in the dashboard.
"""

from __future__ import annotations

import asyncio
import logging
import re
from html import escape
from typing import Any
from urllib.parse import urlsplit

from .site_registry import (
    STAGE_TITLES,
    SiteAnalysis,
    analyze_custom_site,
    validate_site_url,
)

log = logging.getLogger(__name__)

AI_TIMEOUT_SECONDS = 120

_URL_RE = re.compile(r"(https?://\S+|(?:[\w-]+\.)+[a-z]{2,}(?:/\S*)?)", re.I)


def parse_request(raw: str) -> tuple[str, str]:
    """Return ``(name, url_text)`` from "name | link", "link | name" or "name link"."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("نام و لینک سایت را بفرست.")
    if "|" in text:
        left, right = (part.strip() for part in text.split("|", 1))
        if _URL_RE.fullmatch(left) and not _URL_RE.fullmatch(right):
            left, right = right, left
        return left, right
    match = _URL_RE.search(text)
    if not match:
        raise ValueError("لینک سایت پیدا نشد. مثال: <code>پونیشا | https://ponisha.ir</code>")
    url = match.group(0).strip()
    name = (text[: match.start()] + " " + text[match.end() :]).strip(" -–—:،,")
    return name, url


def default_name(base_url: str) -> str:
    host = urlsplit(base_url).hostname or "site"
    return host.removeprefix("www.")


def normalize_url_text(url_text: str) -> str:
    url_text = url_text.strip().strip("<>")
    if not re.match(r"https?://", url_text, re.I):
        url_text = "https://" + url_text
    return url_text


async def assess_request(base_url: str, llm: Any | None) -> tuple[SiteAnalysis | None, dict[str, Any]]:
    """Run scenario checks and (when an LLM is available) the AI business analysis.

    Never raises for "site looks wrong": the verdict is data for the admin.
    """
    report: dict[str, Any] = {
        "verdict": "unavailable",
        "headline": "تحلیل هوش مصنوعی انجام نشد؛ بررسی دستی لازم است.",
        "confidence": 0.0,
        "summary": "",
        "reasons": [],
        "signals": [],
        "risks": [],
        "listing_path": "",
        "login_path": "",
    }
    if llm is None:
        report["reasons"].append("کلید هوش مصنوعی سیستم تنظیم نشده بود.")
        return None, report
    try:
        analysis = await asyncio.wait_for(analyze_custom_site(base_url, llm), AI_TIMEOUT_SECONDS)
    except ValueError as exc:
        report.update(
            verdict="needs_review",
            headline="AI نتوانست ساختار بازار پروژه را تأیید کند.",
        )
        report["reasons"].append(str(exc)[:300])
        return None, report
    except Exception as exc:  # network / provider trouble must not lose the request
        log.info("[SITE_REQUEST] assessment unavailable error_type=%s", type(exc).__name__)
        report["reasons"].append(f"خطای فنی در تحلیل ({type(exc).__name__}).")
        return None, report
    report.update(
        verdict="looks_ok",
        headline="AI این سایت را یک بازار فریلنسری تشخیص داد.",
        confidence=float(analysis.confidence),
        summary=analysis.summary,
        signals=list(analysis.trust_signals),
        risks=list(analysis.trust_risks),
        listing_path=analysis.listing_path,
        login_path=analysis.login_path,
    )
    report["reasons"] = list(analysis.evidence)[:4]
    return analysis, report


_VERDICT_BADGE = {
    "looks_ok": "🟢 مناسب به نظر می‌رسد",
    "needs_review": "🟡 نیاز به بررسی دقیق",
    "unavailable": "⚪️ تحلیل خودکار در دسترس نبود",
}


def admin_report_text(record: dict[str, Any]) -> str:
    report = record.get("ai_report") or {}
    lines = [
        f"🌐 <b>{escape(str(record.get('name') or ''))}</b>",
        f"دامنه: <code>{escape(str(record.get('base_url') or ''))}</code>",
        f"شناسه: <code>{escape(str(record.get('site_id') or ''))}</code>",
        f"مرحله: {STAGE_TITLES.get(str(record.get('status')), escape(str(record.get('status'))))}",
        f"درخواست‌دهنده: <code>{escape(str(record.get('requested_by') or '—'))}</code>",
        "",
        f"<b>ارزیابی AI:</b> {_VERDICT_BADGE.get(str(report.get('verdict')), '—')}",
        escape(str(report.get("headline") or "")),
    ]
    if report.get("confidence"):
        lines.append(f"اطمینان: {float(report['confidence']):.0%}")
    if report.get("summary"):
        lines.append(escape(str(report["summary"])))
    for item in report.get("reasons") or []:
        lines.append(f"• {escape(str(item))}")
    if report.get("signals"):
        lines.append("✔️ نشانه‌های اعتماد: " + "، ".join(escape(str(x)) for x in report["signals"]))
    if report.get("risks"):
        lines.append("⚠️ پیدا نشد: " + "، ".join(escape(str(x)) for x in report["risks"]))
    lines.append("\n<i>این ارزیابی فقط نشانه‌های عمومی سایت را می‌سنجد و جایگزین بررسی مستقل شما نیست.</i>")
    history = record.get("history") or []
    if len(history) > 1:
        lines.append("\n<b>تاریخچه</b>")
        for ev in history[-5:]:
            note = f" — {escape(str(ev.get('note')))}" if ev.get("note") else ""
            lines.append(f"· {escape(str(ev.get('at', ''))[:16])} {escape(str(ev.get('action', '')))}{note}")
    return "\n".join(lines)


_NEXT_ACTIONS = {
    "pending_review": [("🛠 تأیید و شروع طراحی مسیر", "accept"), ("❌ رد", "reject")],
    "in_integration": [("🧪 شروع آزمون (فقط ادمین)", "test"), ("❌ رد", "reject")],
    "testing": [("✅ ثبت نهایی برای همه", "live"), ("❌ رد", "reject")],
    "approved": [("⏸ بازگشت به آزمون", "suspend")],
}


def admin_detail_keyboard(record: dict[str, Any]) -> dict:
    sid = str(record.get("site_id"))
    rows = [
        [{"text": text, "callback_data": f"site-review:{action}:{sid}"}]
        for text, action in _NEXT_ACTIONS.get(str(record.get("status")), [])
    ]
    rows.append([{"text": "↩️ فهرست سایت‌ها", "callback_data": "site-review:list"}])
    return {"inline_keyboard": rows}


def admin_list_text(records: list[dict[str, Any]]) -> str:
    if not records:
        return "🌐 <b>سایت‌ها</b>\nهنوز درخواستی ثبت نشده است."
    lines = ["🌐 <b>درخواست‌های سایت</b>", "روی هر مورد بزن تا گزارش و اقدام‌ها را ببینی.", ""]
    for item in records:
        lines.append(f"{STAGE_TITLES.get(str(item.get('status')), '')} — {escape(str(item.get('name')))}")
    return "\n".join(lines)


def admin_list_keyboard(records: list[dict[str, Any]]) -> dict:
    rows = [
        [
            {
                "text": f"{str(STAGE_TITLES.get(str(r.get('status')), '')).split(' ')[0]} {r.get('name')}",
                "callback_data": f"site-review:view:{r.get('site_id')}",
            }
        ]
        for r in records[:20]
    ]
    rows.append([{"text": "↩️ پنل ادمین", "callback_data": "admin:main"}])
    return {"inline_keyboard": rows}


def requester_message(record: dict[str, Any], stage: str, note: str = "") -> str:
    name = escape(str(record.get("name") or ""))
    if stage == "approved_for_integration":
        return f"🛠 درخواست «{name}» پذیرفته شد؛ مسیر ارسال پیشنهاد اختصاصی این سایت در حال طراحی است."
    if stage == "testing":
        return f"🧪 «{name}» وارد مرحلهٔ آزمون شد. به‌زودی برای همه فعال می‌شود."
    if stage == "live":
        return f"🎉 «{name}» حالا فعال است! از /sites انتخابش کن و حسابت را وصل کن."
    if stage == "rejected":
        extra = f"\nدلیل: {escape(note)}" if note else ""
        return f"❌ درخواست «{name}» پذیرفته نشد.{extra}"
    return ""


def validate_for_request(url_text: str) -> str:
    return validate_site_url(normalize_url_text(url_text))


_ADAPTER_TEMPLATE = '''"""{name} ({host}) — hand-built proposal route. Generated by `bidpilot site-scaffold`."""

from __future__ import annotations

from pathlib import Path

from ..html_market import HtmlMarketSource, load_yaml_settings
from ..registry import register_source

_CONFIG_PATH = Path(__file__).with_name("config.yaml")


def load_default_settings() -> dict:
    return load_yaml_settings(_CONFIG_PATH)


@register_source("{site_id}")
class {cls}Source(HtmlMarketSource):
    name = "{site_id}"
    config_file = _CONFIG_PATH
    default_base_url = "{base_url}"


__all__ = ["{cls}Source", "load_default_settings"]
'''

_CONFIG_TEMPLATE = """# {name} — {base_url}
# Fill in the selectors / proposal route by hand, then run `bidpilot sources`.
# Request notes from the AI assessment (hints only, verify manually):
#   listing: {listing}
#   login:   {login}
base_url: "{base_url}"
"""


def scaffold_site_package(record: dict[str, Any], sources_dir: Any) -> list[str]:
    """Create ``sources/<package>/`` for an accepted request. Returns created file paths."""
    from pathlib import Path

    site_id = str(record["site_id"])
    package = re.sub(r"[^a-z0-9_]+", "_", site_id.lower()).strip("_")
    if not package or package[0].isdigit():
        package = "site_" + package
    target = Path(sources_dir) / package
    if target.exists():
        raise FileExistsError(f"{target} already exists")
    cls = "".join(part.capitalize() for part in package.split("_")) or "Site"
    report = record.get("ai_report") or {}
    target.mkdir(parents=True)
    files = {
        "__init__.py": f'from .adapter import {cls}Source\n\n__all__ = ["{cls}Source"]\n',
        "adapter.py": _ADAPTER_TEMPLATE.format(
            name=str(record.get("name", "")).replace('"', "'"),
            host=urlsplit(str(record["base_url"])).hostname or "",
            site_id=site_id,
            cls=cls,
            base_url=str(record["base_url"]).rstrip("/"),
        ),
        "config.yaml": _CONFIG_TEMPLATE.format(
            name=str(record.get("name", "")).replace("\n", " "),
            base_url=str(record["base_url"]).rstrip("/"),
            listing=str(report.get("listing_path") or "?").replace("\n", " "),
            login=str(report.get("login_path") or "?").replace("\n", " "),
        ),
    }
    for fname, content in files.items():
        (target / fname).write_text(content, encoding="utf-8")
    return [str(target / f) for f in files]
