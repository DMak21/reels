"""Tiny terminal-progress helpers shared by the long-running stages.

No dependencies, no fancy TUI — just clear, greppable lines with a running
count, elapsed time, throughput, and an ETA so you can tell at a glance whether
a multi-hundred-reel run is healthy or stuck.
"""
from __future__ import annotations

import time


def fmt_duration(seconds: float) -> str:
    """Human-friendly h/m/s, e.g. '1h03m', '4m12s', '9s'."""
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def fmt_size(num_bytes: int) -> str:
    """Human-friendly bytes, e.g. '4.2MB', '812KB'."""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f}{unit}" if unit != "B" else f"{int(size)}B"
        size /= 1024


class Ticker:
    """Progress tracker for a stream of unknown total (e.g. a paged feed).

    Unlike Progress, there's no %/ETA (the total isn't known upfront). Tracks a
    running count and elapsed time so a long run visibly makes headway.

    Usage:
        t = Ticker(unit="reel")
        for item in stream:
            t.start(label)     # "[3] label"
            ...work...
            t.done(note)       # "    ok in 2s  (elapsed 1m04s)  4.2MB"
        t.summary()            # "Done: 3 reel(s) in 1m04s (1 failed)."
    """

    def __init__(self, unit: str = "item"):
        self.unit = unit
        self.n = 0
        self.failed = 0
        self._t0 = time.monotonic()
        self._item_t0 = self._t0

    def start(self, label: str) -> None:
        self.n += 1
        self._item_t0 = time.monotonic()
        print(f"[{self.n}] {label}", flush=True)

    def done(self, note: str = "") -> None:
        item_secs = time.monotonic() - self._item_t0
        elapsed = fmt_duration(time.monotonic() - self._t0)
        extra = f"  {note}" if note else ""
        print(f"    ok in {fmt_duration(item_secs)}  (elapsed {elapsed}){extra}", flush=True)

    def fail(self, reason: str) -> None:
        self.failed += 1
        print(f"    ! failed: {reason}", flush=True)

    def summary(self) -> None:
        elapsed = fmt_duration(time.monotonic() - self._t0)
        failed = f", {self.failed} failed" if self.failed else ""
        print(f"Done: {self.n} {self.unit}(s) in {elapsed}{failed}.", flush=True)


class Progress:
    """Tracks progress over a known number of items and prints per-item lines.

    Usage:
        p = Progress(total, unit="reel")
        for item in items:
            p.start(label)       # prints "[3/120] label ..."
            ...work...
            p.done(note)         # prints "    ok in 4s  (2%, ETA 8m)"
        p.summary()              # prints final "Done: 120 reel(s) in 8m (2 failed)"
    """

    def __init__(self, total: int, unit: str = "item"):
        self.total = total
        self.unit = unit
        self.n = 0
        self.failed = 0
        self._t0 = time.monotonic()
        self._item_t0 = self._t0

    def start(self, label: str) -> None:
        self.n += 1
        self._item_t0 = time.monotonic()
        print(f"[{self.n}/{self.total}] {label}", flush=True)

    def done(self, note: str = "") -> None:
        item_secs = time.monotonic() - self._item_t0
        elapsed = time.monotonic() - self._t0
        pct = 100 * self.n / self.total if self.total else 100
        # ETA from the average rate so far (steadier than last-item time).
        avg = elapsed / self.n if self.n else 0
        remaining = avg * (self.total - self.n)
        eta = f", ETA {fmt_duration(remaining)}" if self.n < self.total else ""
        extra = f"  {note}" if note else ""
        print(
            f"    ok in {fmt_duration(item_secs)}"
            f"  ({pct:.0f}%{eta}){extra}",
            flush=True,
        )

    def fail(self, reason: str) -> None:
        self.failed += 1
        print(f"    ! failed: {reason}", flush=True)

    def summary(self) -> None:
        elapsed = fmt_duration(time.monotonic() - self._t0)
        failed = f", {self.failed} failed" if self.failed else ""
        print(f"Done: {self.n} {self.unit}(s) in {elapsed}{failed}.", flush=True)
