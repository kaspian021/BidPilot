import asyncio
import json
import logging
import time
from pathlib import Path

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
        obs.event(
            "bid_result", logging.WARNING, status="failed", message="field_fill_failed field=amount (count=0)"
        )
    with obs.bind(source="parscoders", project="2"):
        obs.event(
            "bid_result", logging.WARNING, status="failed", message="field_fill_failed field=amount (count=0)"
        )
        obs.event("project_skipped", reason="budget too low")
    with obs.span("fetch_projects"):
        pass
    text = build_digest(read_events(events_path))
    assert "failed=2" in text
    assert "2× field_fill_failed field=amount (count=#)" in text
    assert "budget too low" in text
    assert "fetch_projects" in text


def test_turning_logging_off_removes_diagnostics_but_keeps_real_data(tmp_path, monkeypatch):
    from bidpilot import logging_utils as lu
    from bidpilot.settings_store import SettingsStore

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(lu, "LOG_DIR", tmp_path / "data/logs")
    monkeypatch.setattr(lu, "LOG_FILE", tmp_path / "data/logs/bidpilot.log")
    monkeypatch.setattr(lu, "LEGACY_LOG_FILE", tmp_path / "data/bidpilot.log")
    monkeypatch.setattr(lu, "DEBUG_DIR", tmp_path / "data/browser_debug")
    monkeypatch.setattr(obs, "EVENTS_FILE", tmp_path / "data/logs/events.jsonl")
    (tmp_path / "data/logs").mkdir(parents=True)
    (tmp_path / "data/browser_debug").mkdir()
    keep = {
        tmp_path / "data/settings.json": "{}",
        tmp_path / "data/bidpilot.db": "db",
        tmp_path / "data/vault.bin": "secret",
    }
    for path, text in keep.items():
        path.write_text(text)
    gone = [
        tmp_path / "data/logs/bidpilot.log",
        tmp_path / "data/logs/bidpilot.log.1",
        tmp_path / "data/logs/events.jsonl",
        tmp_path / "data/logs/digest.md",
        tmp_path / "data/bidpilot.log",
        tmp_path / "data/browser_debug/x-submit-not-found.png",
        tmp_path / "data/browser_debug/x-submit-not-found.html",
    ]
    for path in gone:
        path.write_text("x")
    store = SettingsStore(tmp_path / "data/settings.json")
    lu.setup_file_logging(store, enabled=False)
    assert not any(p.exists() for p in gone)
    assert all(p.read_text() == text for p, text in keep.items())
    assert not any(getattr(h, "_bidpilot_events", False) for h in logging.getLogger().handlers)
    obs.event("after_off")
    assert not (tmp_path / "data/logs/events.jsonl").exists()


def test_purge_removes_everything_diagnostic_and_keeps_site_data(tmp_path, monkeypatch):
    from bidpilot import logging_utils as lu

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(lu, "LOG_DIR", Path("data/logs"))
    monkeypatch.setattr(lu, "DEBUG_DIR", Path("data/browser_debug"))
    monkeypatch.setattr(lu, "LEGACY_LOG_FILE", Path("data/bidpilot.log"))
    for rel in (
        "data/logs/bidpilot.log",
        "data/logs/bidpilot.log.2",
        "data/logs/events.jsonl.1",
        "data/logs/digest.md",
        "data/logs/odd.txt",
        "data/browser_debug/x.png",
        "data/browser_debug/y.html",
        "data/browser_debug/z.bin",
        "data/debug/inspect.html",
        "data/bidpilot.log",
    ):
        f = Path(rel)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x")
    keep = [Path("data/sitepaths/ponisha.json"), Path("data/bidpilot.sqlite3")]
    for f in keep:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("keep")
    out = lu.purge_diagnostics()
    assert out == {"removed": 10, "locked": 0} and lu.LAST_PURGE == out
    assert not Path("data/logs").exists() and not Path("data/browser_debug").exists()
    assert all(f.exists() for f in keep)
