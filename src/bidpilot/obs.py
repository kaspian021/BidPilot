"""Observability: context, structured events, timing spans, stall watchdog.

Goals
-----
* Every log line says *what the bot was doing* (run / cycle / source / project / stage).
* A machine-readable ``data/logs/events.jsonl`` that the ``bidpilot logs`` command
  (and ``digest.py``) turns into a short report: what failed, why, what was slow.
* Problems nobody sees are made visible: event-loop stalls (with the stack that
  blocked it), slow spans, unhandled exceptions in any thread/task, heartbeat.
* Noisy libraries (aiosqlite, httpx, ...) are silenced so signal stays readable.

Everything here is best-effort: observability must never break the bot.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import os
import sys
import threading
import time
import traceback
import uuid
from collections import Counter, deque
from collections.abc import Iterator
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

EVENTS_FILE = Path("data/logs/events.jsonl")
EVENTS_MAX_BYTES = 10 * 1024 * 1024
EVENTS_BACKUPS = 3

#: libraries that produce DEBUG floods and no actionable information
NOISY_LOGGERS = {
    "aiosqlite": logging.WARNING,
    "httpx": logging.WARNING,
    "httpcore": logging.WARNING,
    "hpack": logging.WARNING,
    "asyncio": logging.WARNING,
    "urllib3": logging.WARNING,
    "telegram": logging.INFO,
    "apscheduler": logging.INFO,
    "PIL": logging.WARNING,
}

SLOW_SPAN_SECONDS = 20.0
STALL_SECONDS = 2.0
HEARTBEAT_SECONDS = 60.0

_ctx: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("bidpilot_ctx", default=None)
_events_log = logging.getLogger("bidpilot.event")
_installed = False
_state_lock = threading.Lock()

#: in-process counters (also embedded in heartbeat events)
COUNTERS: Counter[str] = Counter()
RECENT_ERRORS: deque[dict[str, Any]] = deque(maxlen=50)

#: why running work was cancelled (set by the stop path, read by the cancelled span)
_STOP_REASON = ""


def set_stop_reason(reason: str) -> None:
    """Record why the current work is about to be cancelled (best-effort)."""
    global _STOP_REASON
    _STOP_REASON = str(reason or "")[:200]


def stop_reason() -> str:
    return _STOP_REASON


def new_id(prefix: str = "") -> str:
    return f"{prefix}{uuid.uuid4().hex[:6]}"


def current_context() -> dict[str, Any]:
    return dict(_ctx.get() or {})


def context_text() -> str:
    ctx = _ctx.get() or {}
    return " ".join(f"{k}={v}" for k, v in ctx.items() if v not in (None, "")) if ctx else ""


@contextlib.contextmanager
def bind(**fields: Any) -> Iterator[dict[str, Any]]:
    """Attach fields (cycle, source, project, stage, ...) to every log line inside."""
    merged = {**(_ctx.get() or {}), **{k: v for k, v in fields.items() if v is not None}}
    token = _ctx.set(merged)
    try:
        yield merged
    finally:
        try:
            _ctx.reset(token)
        except ValueError:  # closed from another context (task cancelled / GC)
            pass


class ContextFilter(logging.Filter):
    """Adds ``record.ctx`` (e.g. ``cycle=c1a2b source=parscoders project=624401``)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "ctx"):
            record.ctx = context_text()
        return True


class ContextFormatter(logging.Formatter):
    """Human-readable line with the context appended in brackets, secrets scrubbed."""

    def __init__(self) -> None:
        super().__init__("%(asctime)s | %(levelname)-7s | %(name)s | %(message)s", "%Y-%m-%d %H:%M:%S")

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        ctx = getattr(record, "ctx", "") or context_text()
        if ctx:
            first, sep, rest = text.partition("\n")
            text = f"{first}  [{ctx}]{sep}{rest}"
        return _scrub(text)


def _scrub(text: str) -> str:
    try:
        from .logging_utils import scrub_sensitive

        return scrub_sensitive(text)
    except Exception:
        return text


class JsonlFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
        }
        ev = getattr(record, "bp_event", None)
        if ev:
            data["event"] = ev
            data.update(getattr(record, "bp_fields", {}) or {})
        else:
            data["event"] = "log"
            data["msg"] = record.getMessage()
        ctx = getattr(record, "bp_ctx", None)
        if ctx is None:
            ctx = current_context()
        if ctx:
            data["ctx"] = ctx
        if record.exc_info:
            data["exc"] = "".join(traceback.format_exception(*record.exc_info))[-3000:]
        try:
            return _scrub(json.dumps(data, ensure_ascii=False, default=str))
        except Exception:  # pragma: no cover
            return json.dumps({"event": "log", "msg": "unserialisable record"})


class _FloodGuard(logging.Filter):
    """Drop exact repeats of the same WARNING+/INFO message within a short window."""

    def __init__(self, window: float = 30.0, limit: int = 5) -> None:
        super().__init__()
        self.window, self.limit = window, limit
        self._seen: dict[tuple[str, str], tuple[float, int]] = {}

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "bp_event", None) or record.levelno < logging.INFO:
            return True
        key = (record.name, str(record.msg)[:200])
        now = time.monotonic()
        start, count = self._seen.get(key, (now, 0))
        if now - start > self.window:
            start, count = now, 0
        count += 1
        self._seen[key] = (start, count)
        if len(self._seen) > 2000:
            self._seen.clear()
        return count <= self.limit


def event(name: str, level: int = logging.INFO, **fields: Any) -> None:
    """Emit a structured event (goes to events.jsonl and, as text, to the normal log)."""
    try:
        COUNTERS[name] += 1
        if level >= logging.ERROR:
            RECENT_ERRORS.append(
                {"ts": time.time(), "event": name, **{k: str(v)[:200] for k, v in fields.items()}}
            )
        text = " ".join(f"{k}={_short(v)}" for k, v in fields.items())
        _events_log.log(
            level,
            "[%s] %s",
            name.upper(),
            text,
            extra={"bp_event": name, "bp_fields": fields, "bp_ctx": current_context()},
        )
    except Exception:  # pragma: no cover
        pass


def _short(value: Any, limit: int = 160) -> str:
    text = str(value).replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


@contextlib.contextmanager
def span(name: str, *, slow: float = SLOW_SPAN_SECONDS, **fields: Any) -> Iterator[dict[str, Any]]:
    """Time a block. Emits ``span`` event (DEBUG when fast, WARNING when slow, ERROR on exception).

    The yielded dict may be filled with extra result fields (``out["count"] = 3``).
    """
    out: dict[str, Any] = {}
    started = time.monotonic()
    try:
        yield out
    except BaseException as exc:
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, GeneratorExit)):
            event(
                "span",
                logging.WARNING,
                span=name,
                ms=_ms(started),
                ok=False,
                cancelled=True,
                reason=stop_reason() or "unspecified",
                **fields,
                **out,
            )
        else:
            event(
                "span",
                logging.ERROR,
                span=name,
                ms=_ms(started),
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
                **fields,
                **out,
            )
        raise
    else:
        ms = _ms(started)
        level = logging.WARNING if ms / 1000 >= slow else logging.DEBUG
        event("span", level, span=name, ms=ms, ok=True, slow=ms / 1000 >= slow, **fields, **out)


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


# --------------------------------------------------------------------------- #
# Watchdog: event-loop stalls, heartbeat, unhandled exceptions
# --------------------------------------------------------------------------- #
class Watchdog:
    """Detect a blocked event loop and report the exact code that blocked it."""

    def __init__(self, loop: asyncio.AbstractEventLoop, main_thread_id: int | None = None) -> None:
        self.loop = loop
        self.main_thread_id = main_thread_id or threading.get_ident()
        self._beat = time.monotonic()
        self._stop = threading.Event()
        self._task: asyncio.Task[None] | None = None
        self._thread: threading.Thread | None = None
        self._reported = False
        self._last_heartbeat = time.monotonic()
        self.stalls = 0

    async def _ticker(self) -> None:
        while True:
            self._beat = time.monotonic()
            await asyncio.sleep(0.5)

    def start(self) -> None:
        self._task = self.loop.create_task(self._ticker(), name="bidpilot-watchdog-tick")
        self._thread = threading.Thread(target=self._run, name="bidpilot-watchdog", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()

    def _run(self) -> None:
        while not self._stop.wait(0.5):
            late = time.monotonic() - self._beat
            if late >= STALL_SECONDS and not self._reported:
                self._reported = True
                self.stalls += 1
                frame = sys._current_frames().get(self.main_thread_id)
                stack = "".join(traceback.format_stack(frame)[-8:]) if frame else "n/a"
                event("loop_stall", logging.ERROR, blocked_seconds=round(late, 1), stack=stack[-1800:])
            elif late < STALL_SECONDS and self._reported:
                self._reported = False
                event("loop_recovered", logging.WARNING, total_stalls=self.stalls)
            if time.monotonic() - self._last_heartbeat >= HEARTBEAT_SECONDS:
                self._last_heartbeat = time.monotonic()
                self._heartbeat()

    def _heartbeat(self) -> None:
        try:
            tasks = len(asyncio.all_tasks(self.loop))
        except Exception:
            tasks = -1
        event(
            "heartbeat",
            logging.DEBUG,
            tasks=tasks,
            threads=threading.active_count(),
            rss_mb=_rss_mb(),
            stalls=self.stalls,
            errors=sum(v for k, v in COUNTERS.items() if k.endswith("_error")),
        )


def _rss_mb() -> float | None:
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(usage / (1024 * 1024 if sys.platform == "darwin" else 1024), 1)
    except Exception:
        pass
    try:  # Windows
        import ctypes
        from ctypes import wintypes

        class _PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (n, ctypes.c_size_t)
                for n in (
                    "PeakWorkingSetSize",
                    "WorkingSetSize",
                    "QuotaPeakPagedPoolUsage",
                    "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage",
                    "QuotaNonPagedPoolUsage",
                    "PagefileUsage",
                    "PeakPagefileUsage",
                )
            ]

        pmc = _PMC()
        pmc.cb = ctypes.sizeof(pmc)
        ctypes.windll.psapi.GetProcessMemoryInfo(  # type: ignore[attr-defined]
            ctypes.windll.kernel32.GetCurrentProcess(),  # type: ignore[attr-defined]
            ctypes.byref(pmc),
            pmc.cb,
        )
        return round(pmc.WorkingSetSize / (1024 * 1024), 1)
    except Exception:
        return None


_watchdog: Watchdog | None = None


def start_watchdog() -> Watchdog | None:
    """Start the stall watchdog on the running loop (idempotent)."""
    global _watchdog
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    with _state_lock:
        if _watchdog is not None and _watchdog.loop is loop:
            return _watchdog
        if _watchdog is not None:
            _watchdog.stop()
        _watchdog = Watchdog(loop)
        _watchdog.start()
    event("watchdog_started", stall_threshold_s=STALL_SECONDS, heartbeat_s=HEARTBEAT_SECONDS)
    loop.set_exception_handler(_loop_exception_handler)
    return _watchdog


def stop_watchdog() -> None:
    global _watchdog
    with _state_lock:
        if _watchdog:
            _watchdog.stop()
            _watchdog = None


def _loop_exception_handler(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
    exc = context.get("exception")
    event(
        "unhandled_task_error",
        logging.ERROR,
        message=context.get("message", ""),
        error=f"{type(exc).__name__}: {exc}" if exc else "",
        trace="".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-2000:] if exc else "",
    )


def _install_excepthooks() -> None:
    prev_hook = sys.excepthook

    def hook(exc_type: type[BaseException], exc: BaseException, tb: Any) -> None:
        if not issubclass(exc_type, KeyboardInterrupt):
            event(
                "crash",
                logging.CRITICAL,
                error=f"{exc_type.__name__}: {exc}",
                trace="".join(traceback.format_exception(exc_type, exc, tb))[-3000:],
            )
        prev_hook(exc_type, exc, tb)

    sys.excepthook = hook
    prev_thread = threading.excepthook

    def thread_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is not SystemExit:
            event(
                "thread_error",
                logging.ERROR,
                thread=getattr(args.thread, "name", "?"),
                error=f"{args.exc_type.__name__}: {args.exc_value}",
                trace="".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))[
                    -2000:
                ],
            )
        prev_thread(args)

    threading.excepthook = thread_hook


# --------------------------------------------------------------------------- #
# Installation
# --------------------------------------------------------------------------- #
def silence_noisy_loggers() -> None:
    for name, level in NOISY_LOGGERS.items():
        logging.getLogger(name).setLevel(level)


def install(
    level: int = logging.INFO,
    *,
    events_file: Path | None = None,
    console: bool = True,
    hooks: bool = True,
    events: bool = True,
) -> None:
    """Idempotently set up context filter, console format, JSONL events file, noise control."""
    global _installed
    root = logging.getLogger()
    root.setLevel(min(level, logging.DEBUG) if root.level == logging.NOTSET else root.level)
    # the events logger always records everything (level filtering is done per handler)
    _events_log.setLevel(logging.DEBUG)
    silence_noisy_loggers()
    ctx_filter = ContextFilter()
    guard = _FloodGuard()

    if console:
        for handler in root.handlers:
            if getattr(handler, "_bidpilot_console", False):
                break
        else:
            handler = logging.StreamHandler()
            handler._bidpilot_console = True  # type: ignore[attr-defined]
            handler.setLevel(level)
            handler.setFormatter(ContextFormatter())
            handler.addFilter(ctx_filter)
            handler.addFilter(guard)
            # drop a basicConfig-installed duplicate console handler
            for other in list(root.handlers):
                if type(other) is logging.StreamHandler and not getattr(other, "_bidpilot_console", False):
                    root.removeHandler(other)
            root.addHandler(handler)

    if events:
        enable_events(True, events_file)
    if hooks and not _installed:
        _install_excepthooks()
    if not _installed:
        _installed = True
        event(
            "process_start",
            pid=os.getpid(),
            python=sys.version.split()[0],
            platform=sys.platform,
            run=_run_id(),
        )


def enable_events(enabled: bool, events_file: Path | None = None) -> None:
    """Attach/detach the events.jsonl handler (follows the admin "logging" switch)."""
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "_bidpilot_events", False):
            if enabled:
                return
            root.removeHandler(h)
            try:
                h.close()  # Windows cannot delete an open file
            except Exception:  # pragma: no cover
                pass
    if not enabled:
        return
    path = events_file or EVENTS_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        jh = RotatingFileHandler(
            path, maxBytes=EVENTS_MAX_BYTES, backupCount=EVENTS_BACKUPS, encoding="utf-8"
        )
        jh._bidpilot_events = True  # type: ignore[attr-defined]
        jh.setLevel(logging.DEBUG)
        jh.setFormatter(JsonlFormatter())
        jh.addFilter(_NoiseFilter())
        root.addHandler(jh)
    except Exception as exc:  # pragma: no cover
        logging.getLogger(__name__).warning("events.jsonl unavailable: %s", exc)


class _NoiseFilter(logging.Filter):
    """JSONL keeps DEBUG only for our own events/loggers; third parties need WARNING+."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            return True
        return record.name.startswith("bidpilot")


_RUN_ID = new_id("r")


def _run_id() -> str:
    return _RUN_ID


def run_id() -> str:
    return _RUN_ID
