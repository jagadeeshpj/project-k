"""Local performance log (MR-58/MR-60). Stdlib only, never blocks the request path.

record() timestamps an event, keeps it in an in-memory ring (last 10k, feeds summary()) and hands it to ONE background
writer thread that appends JSONL to <db dir>/perf-logs/perf-YYYYMMDD.jsonl (IST day, 7 days kept). A full queue drops
the event and counts it. Only allowlisted scalar fields are stored: never bodies, query strings, headers, tokens,
questions, prices or holdings.

Hooks for other modules (one line each, the integrator adds them):
    from backend import perf_log
    with perf_log.timed("stage", "stage1"): ...                      # shortlist stages
    with perf_log.timed("provider", "upstox.quotes", symbols=n): ...  # provider calls
    with perf_log.timed("ai", "router.ranked"): ...                   # AI calls
    @perf_log.timed("stage", "rank")                                  # or as a decorator
"""
import json
import math
import queue
import threading
import time
from collections import deque
from contextlib import ContextDecorator
from datetime import datetime, timedelta, timezone
from pathlib import Path

from backend.activity import SECRET

KINDS = {"http", "stage", "ai", "provider", "client"}
FIELDS = {"route", "method", "status", "ok", "symbols", "cache_hit"}
KEEP_DAYS = 7
IST = timezone(timedelta(hours=5, minutes=30))
clock = time.time  # tests replace this
_q: queue.Queue = queue.Queue(maxsize=5000)
_ring: deque = deque(maxlen=10000)
_s = {"dir": None, "enabled": True, "dropped": 0, "thread": None}


def _clean(value):
    if isinstance(value, bool) or isinstance(value, (int, float)):
        return value
    return SECRET.sub("[redacted]", str(value).split("?")[0])[:80]


def _day(epoch):
    return datetime.fromtimestamp(epoch, IST).strftime("%Y%m%d")


def enabled():
    return _s["enabled"] and _s["dir"] is not None


def set_enabled(value):
    _s["enabled"] = bool(value)


def dropped():
    return _s["dropped"]


def record(kind, name, ms, **fields):
    if not enabled() or kind not in KINDS:
        return
    now = clock()
    event = {"ts": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="milliseconds"), "kind": kind,
             "name": _clean(name), "ms": round(float(ms), 2),
             **{k: _clean(v) for k, v in fields.items() if k in FIELDS and v is not None}}
    _ring.append(event)
    try:
        _q.put_nowait((now, json.dumps(event, separators=(",", ":"))))
    except queue.Full:
        _s["dropped"] += 1


class timed(ContextDecorator):
    def __init__(self, kind, name, **fields):
        self.kind, self.name, self.fields = kind, name, fields

    def __enter__(self):
        self.t0 = time.perf_counter()
        return self

    def __exit__(self, exc_type, *_):
        record(self.kind, self.name, (time.perf_counter() - self.t0) * 1000, ok=exc_type is None, **self.fields)
        return False


def _prune(folder, today):
    cutoff = datetime.strptime(today, "%Y%m%d") - timedelta(days=KEEP_DAYS - 1)
    for path in folder.glob("perf-????????.jsonl"):
        try:
            if datetime.strptime(path.name[5:13], "%Y%m%d") < cutoff:
                path.unlink()
        except (ValueError, OSError):
            pass


def _writer(folder):
    handle = day = None
    while True:
        item = _q.get()
        try:
            if item is None:
                break
            if _day(item[0]) != day:
                if handle:
                    handle.close()
                day = _day(item[0])
                handle = open(folder / f"perf-{day}.jsonl", "a", encoding="utf-8")
                _prune(folder, day)
            handle.write(item[1] + "\n")
            if _q.empty():
                handle.flush()
        except OSError:
            _s["dropped"] += 1
        finally:
            _q.task_done()
    if handle:
        handle.close()


def start(folder, enabled=True):
    stop()
    folder = Path(folder)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        return  # logging is best-effort; stay disabled
    _ring.clear()
    _s.update(dir=folder, enabled=enabled, dropped=0)
    _s["thread"] = threading.Thread(target=_writer, args=(folder,), name="perf-log", daemon=True)
    _s["thread"].start()


def flush():
    if _s["thread"]:
        _q.join()


def stop():
    thread = _s["thread"]
    if thread:
        _q.put(None)  # ponytail: blocks only if the queue is full at shutdown; the writer drains it
        thread.join(timeout=5)
    _s.update(thread=None, dir=None)


def _percentile(sorted_ms, p):
    return sorted_ms[max(0, math.ceil(p / 100 * len(sorted_ms)) - 1)]


def _file_events(since):
    folder = _s["dir"]
    days = {_day(since), _day(clock())}
    for day in sorted(days):
        try:
            lines = (folder / f"perf-{day}.jsonl").read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                yield json.loads(line)
            except ValueError:
                pass


def latency_percentiles(log_dir=None, day=None) -> dict:
    """Read-only per-route/stage latency percentiles from perf-YYYYMMDD.jsonl.

    Returns {label: {"n": int, "p50_ms": float, "p95_ms": float, "p99_ms": float, "max_ms": float}}.
    Safe on missing dir, missing file, empty lines, and malformed JSON; zero side effects.
    """
    folder = Path(log_dir) if log_dir is not None else _s["dir"]
    if folder is None:
        return {}
    if day is None:
        day_str = _day(clock())
    else:
        day_str = str(day).strip().replace("-", "")
        if len(day_str) != 8 or not day_str.isdigit():
            return {}
    path = folder / f"perf-{day_str}.jsonl"
    try:
        if not folder.is_dir() or not path.is_file():
            return {}
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}

    groups: dict[str, list[float]] = {}
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        ms = event.get("ms")
        if isinstance(ms, bool) or not isinstance(ms, (int, float)) or not math.isfinite(ms) or ms < 0:
            continue
        name = event.get("name")
        route = event.get("route")
        target = name if name not in (None, "") else route
        if target in (None, ""):
            continue
        kind = event.get("kind")
        label = f"{kind}:{target}" if kind not in (None, "") else str(target)
        groups.setdefault(label, []).append(float(ms))

    out = {}
    for label, values in groups.items():
        values.sort()
        out[label] = {
            "n": len(values),
            "p50_ms": round(float(_percentile(values, 50)), 2),
            "p95_ms": round(float(_percentile(values, 95)), 2),
            "p99_ms": round(float(_percentile(values, 99)), 2),
            "max_ms": round(float(values[-1]), 2),
        }
    return dict(sorted(out.items(), key=lambda kv: (-kv[1]["p95_ms"], kv[0])))


def summary(minutes=15):
    since = clock() - minutes * 60
    stamp = lambda e: datetime.fromisoformat(e["ts"]).timestamp()  # noqa: E731
    events = list(_ring)
    oldest = stamp(events[0]) if events else clock()
    if len(events) == _ring.maxlen and _s["dir"]:  # ring wrapped: older events come from the file
        flush()
        events = [e for e in _file_events(since) if stamp(e) < oldest] + events
    groups = {}
    for event in events:
        if stamp(event) >= since:
            groups.setdefault((event["kind"], event["name"]), []).append(event)
    rows = []
    for (kind, name), items in groups.items():
        ms = sorted(e["ms"] for e in items)
        rows.append({"kind": kind, "name": name, "count": len(ms), "p50": _percentile(ms, 50), "p95": _percentile(ms, 95),
                     "p99": _percentile(ms, 99), "max": ms[-1],
                     "errors": sum(e.get("ok") is False or int(e.get("status") or 0) >= 500 for e in items)})
    rows.sort(key=lambda r: (-r["p95"], r["kind"], r["name"]))
    return {"enabled": enabled(), "minutes": minutes, "dropped": _s["dropped"], "rows": rows}
