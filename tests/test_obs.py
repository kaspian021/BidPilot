import asyncio
import json
import logging
import time

import pytest

from bidpilot import obs
from bidpilot.digest import build_digest, read_events


@pytest.fixture()
def events_path(tmp_path):
    root = logging.getLogger()
    for h in list(root.handlers):  # other tests may have installed the real file handler
        if getattr(h, "_bidpilot_events", False):
            root.removeHandler(h)
    before = list(root.handlers)
    path = tmp_path / "events.jsonl"
    obs.install(logging.INFO, events_file=path, console=False, hooks=False)
    yield path
    for h in list(root.handlers):
        if h not in before:
            root.removeHandler(h)
            h.close()


def _rows(path):
    for h in logging.getLogger().handlers:
        if getattr(h, "_bidpilot_events", False):
            h.flush()
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


def test_event_carries_context_and_scrubs_secrets(events_path):
    with obs.bind(cycle="3", source="parscoders", project="42"):
        obs.event("demo", detail="password=hunter2-secret", n=1)
    row = [r for r in _rows(events_path) if r["event"] == "demo"][0]
    assert row["ctx"] == {"cycle": "3", "source": "parscoders", "project": "42"}
    assert "hunter2-secret" not in json.dumps(row)


def test_span_records_failure_and_slowness(events_path):
    with pytest.raises(ValueError):
        with obs.span("boom", x=1):
            raise ValueError("bad")
    with obs.span("slowish", slow=0.0) as out:
        out["count"] = 2
    rows = [r for r in _rows(events_path) if r["event"] == "span"]
    boom = next(r for r in rows if r["span"] == "boom")
    assert boom["ok"] is False and "ValueError" in boom["error"] and boom["level"] == "ERROR"
    slow = next(r for r in rows if r["span"] == "slowish")
    assert slow["slow"] is True and slow["count"] == 2


def test_aiosqlite_debug_is_silenced(events_path):
    obs.silence_noisy_loggers()
    assert logging.getLogger("aiosqlite").getEffectiveLevel() >= logging.WARNING


def test_watchdog_reports_blocked_loop(events_path, monkeypatch):
    monkeypatch.setattr(obs, "STALL_SECONDS", 0.6)

    async def main():
        wd = obs.start_watchdog()
        await asyncio.sleep(0.3)
        time.sleep(1.4)  # blocks the loop on purpose
        await asyncio.sleep(1.0)
        obs.stop_watchdog()
        return wd

    wd = asyncio.run(main())
    stalls = [r for r in _rows(events_path) if r["event"] == "loop_stall"]
    assert wd.stalls >= 1 and stalls
    assert "time.sleep" in stalls[0]["stack"] or "main" in stalls[0]["stack"]


def test_digest_groups_problems_and_outcomes(events_path):
    with obs.bind(source="parscoders", project="1"):
        obs.event("bid_result", logging.WARNING, status="failed", message="field_fill_failed field=amount (count=0)")
    with obs.bind(source="parscoders", project="2"):
        obs.event("bid_result", logging.WARNING, status="failed", message="field_fill_failed field=amount (count=0)")
        obs.event("project_skipped", reason="budget too low")
    with obs.span("fetch_projects"):
        pass
    text = build_digest(read_events(events_path))
    assert "failed=2" in text
    assert "2× field_fill_failed field=amount (count=#)" in text
    assert "budget too low" in text
    assert "fetch_projects" in text
