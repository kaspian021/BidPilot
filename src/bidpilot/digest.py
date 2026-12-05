"""Turn ``events.jsonl`` into a short, human/LLM-friendly diagnosis report.

The report is what the owner hands over instead of a 500 KB log: it states what
ran, what was submitted, which problems repeat, what was slow and where the
event loop was blocked.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from .obs import EVENTS_FILE

DIGEST_FILE = Path("data/logs/digest.md")


def read_events(
    path: Path | None = None, *, limit: int = 20000, last_run_only: bool = False
) -> list[dict[str, Any]]:
    path = path or EVENTS_FILE
    files = [Path(f"{path}.{i}") for i in (3, 2, 1)] + [path]
    rows: list[dict[str, Any]] = []
    for f in files:
        if not f.exists():
            continue
        try:
            with f.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            continue
    rows = rows[-limit:]
    if last_run_only:
        for i in range(len(rows) - 1, -1, -1):
            if rows[i].get("event") == "process_start":
                return rows[i:]
    return rows


_NUM = re.compile(r"\d+")


def signature(text: str) -> str:
    """Collapse ids/numbers so the same failure groups together."""
    return _NUM.sub("#", str(text))[:160]


def build_digest(rows: list[dict[str, Any]], *, max_items: int = 12) -> str:
    if not rows:
        return "# BidPilot digest\n\nهیچ رویدادی ثبت نشده است (events.jsonl خالی است).\n"
    out: list[str] = ["# BidPilot digest", ""]
    out.append(f"- بازه: `{rows[0].get('ts')}` تا `{rows[-1].get('ts')}` ({len(rows)} رویداد)")
    starts = [r for r in rows if r.get("event") == "process_start"]
    if starts:
        s = starts[-1]
        out.append(f"- فرایند: python {s.get('python')} / {s.get('platform')} / run={s.get('run')}")

    cycles = [r for r in rows if r.get("event") == "cycle_end"]
    out.append(f"- چرخه‌های کامل‌شده: {len(cycles)}")
    if cycles:
        durations = sorted(int(c.get("ms", 0)) for c in cycles)
        out.append(
            f"- مدت چرخه (ثانیه): min={durations[0] / 1000:.0f} median={durations[len(durations) // 2] / 1000:.0f} "
            f"max={durations[-1] / 1000:.0f}"
        )

    # --- per source
    per_source: dict[str, Counter[str]] = defaultdict(Counter)
    for c in rows:
        if c.get("event") == "source_report":
            src = str(c.get("source"))
            for k in ("fetched", "new", "submitted", "dry_run", "skipped", "failed"):
                per_source[src][k] += int(c.get(k) or 0)
    if per_source:
        out += [
            "",
            "## خلاصه‌ی منابع",
            "",
            "| منبع | دریافت | جدید | ارسال‌شده | آزمایشی | ردشده | ناموفق |",
            "|---|---|---|---|---|---|---|",
        ]
        for src, c in per_source.items():
            out.append(
                f"| {src} | {c['fetched']} | {c['new']} | {c['submitted']} | {c['dry_run']} | {c['skipped']} | {c['failed']} |"
            )

    # --- bid outcomes
    bids = [r for r in rows if r.get("event") == "bid_result"]
    if bids:
        by_status = Counter(str(b.get("status")) for b in bids)
        out += [
            "",
            "## نتیجه‌ی ارسال پیشنهادها",
            "",
            ", ".join(f"{k}={v}" for k, v in by_status.most_common()),
        ]
        reasons = Counter(
            signature(b.get("message", "")) for b in bids if str(b.get("status")) != "submitted"
        )
        if reasons:
            out += ["", "علت‌های ناموفق (پرتکرارترین):"]
            for msg, n in reasons.most_common(max_items):
                out.append(f"- {n}× {msg}")

    # --- skip reasons
    skips = Counter(str(r.get("reason")) for r in rows if r.get("event") == "project_skipped")
    if skips:
        out += ["", "## دلیل ردشدن پروژه‌ها", ""]
        out += [f"- {n}× {why}" for why, n in skips.most_common(max_items)]

    # --- problems
    problems = [
        r
        for r in rows
        if r.get("level") in ("ERROR", "CRITICAL") or r.get("event") in ("loop_stall", "crash")
    ]
    if problems:
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for p in problems:
            body = p.get("msg") or p.get("error") or p.get("message") or p.get("reason") or p.get("event")
            groups[f"{p.get('event')}: {signature(body)}"].append(p)
        out += ["", "## مشکل‌ها (گروه‌بندی‌شده)", ""]
        for key, items in sorted(groups.items(), key=lambda kv: -len(kv[1]))[:max_items]:
            last = items[-1]
            ctx = last.get("ctx") or {}
            where = " ".join(
                f"{k}={v}" for k, v in ctx.items() if k in ("source", "project", "stage", "cycle")
            )
            out.append(f"- **{len(items)}×** {key}  \n  آخرین بار: `{last.get('ts')}` {where}")
            detail = last.get("trace") or last.get("stack") or last.get("exc")
            if detail:
                out.append("  ```\n  " + str(detail).strip().replace("\n", "\n  ")[-700:] + "\n  ```")

    # --- slow spans
    spans: dict[str, list[int]] = defaultdict(list)
    for r in rows:
        if r.get("event") == "span" and r.get("ms") is not None:
            spans[str(r.get("span"))].append(int(r["ms"]))
    if spans:
        out += [
            "",
            "## زمان مراحل (ms)",
            "",
            "| مرحله | تعداد | میانگین | p95 | بیشینه | ناموفق |",
            "|---|---|---|---|---|---|",
        ]
        failed = Counter(
            str(r.get("span")) for r in rows if r.get("event") == "span" and r.get("ok") is False
        )
        for name, vals in sorted(spans.items(), key=lambda kv: -sum(kv[1]))[:max_items]:
            vals.sort()
            p95 = vals[min(len(vals) - 1, int(len(vals) * 0.95))]
            out.append(
                f"| {name} | {len(vals)} | {sum(vals) // len(vals)} | {p95} | {vals[-1]} | {failed.get(name, 0)} |"
            )

    # --- LLM
    llm = [r for r in rows if r.get("event") == "llm_call"]
    if llm:
        empty = sum(1 for r in llm if r.get("ok") is False)
        waited = sum(float(r.get("budget_wait_s") or 0) for r in llm)
        out += [
            "",
            "## مدل زبانی",
            "",
            f"- تماس‌ها: {len(llm)}، ناموفق/خالی: {empty}، مجموع انتظار برای بودجه‌ی توکن: {waited:.0f}s",
        ]

    stalls = [r for r in rows if r.get("event") == "loop_stall"]
    if stalls:
        out += [
            "",
            "## بلاک‌شدن event loop",
            "",
            f"- {len(stalls)} بار؛ بیشترین: {max(float(s.get('blocked_seconds') or 0) for s in stalls):.1f}s",
        ]

    out.append("")
    return "\n".join(out)


def write_digest(path: Path | None = None) -> Path | None:
    try:
        target = path or DIGEST_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(build_digest(read_events(last_run_only=True)), encoding="utf-8")
        return target
    except Exception:
        return None
