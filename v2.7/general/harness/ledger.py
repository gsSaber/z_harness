"""A single monotonic clock and integer ledger shared by solver and critic."""

import hashlib
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

UNIT = 100_000_000  # integer ticks in a yuan, billed in whole tokens
MAX_COST = 3 * UNIT
MAX_TIME = 3600
CN = timezone(timedelta(hours=8))


class Stop(Exception):
    """Normal early exit. Always seal the best available checkpoint."""


def digest(data):
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


def encode(x):
    return json.dumps(x, ensure_ascii=False, separators=(",", ":")).encode()


def atomic(path: Path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data if isinstance(data, bytes) else encode(data))
    os.replace(tmp, path)


def price(usage, peak=True):
    hit = usage["prompt_cache_hit_tokens"]
    miss = usage["prompt_cache_miss_tokens"]
    output = usage["completion_tokens"]
    if (
        not all(isinstance(n, int) and n >= 0 for n in (hit, miss, output))
        or hit + miss != usage["prompt_tokens"]
        or hit + miss + output != usage["total_tokens"]
    ):
        raise ValueError("invalid usage")
    return (2 * hit + 100 * miss + 400 * output) * (2 if peak else 1)


def peak_at(t):
    d = datetime.fromtimestamp(t, CN)
    # Do not assume a Chinese weekday is a public holiday.
    return d.weekday() < 5 and (9 <= d.hour < 12 or 14 <= d.hour < 18)


def peak_window(start, end):
    return any(peak_at(t) for t in [start, end, *range(int(start), int(end) + 1, 60)])


class Ledger:
    def __init__(self, folder: Path, limit=MAX_COST, timeout=MAX_TIME):
        if not 0 < limit <= MAX_COST or not 0 < timeout <= MAX_TIME:
            raise ValueError("Hard caps are CNY 3 and 3600 seconds")
        self.folder = folder
        self.start, self.wall = time.monotonic(), time.time()
        self.deadline = self.start + timeout
        self.limit = limit
        self.spent = self.held = self.estimate = self.calls = self.unknown = 0
        self.totals = dict(hit=0, miss=0, output=0, reasoning=0)
        self.index = 0

    @property
    def left(self):
        return self.deadline - time.monotonic()

    @property
    def available(self):
        return self.limit - self.spent - self.held

    def event(self, kind, **data):
        self.index += 1
        info = dict(
            seq=self.index, t=round(time.monotonic() - self.start, 3), kind=kind, **data
        )
        with (self.folder / "events.jsonl").open("ab") as f:
            f.write(encode(info) + b"\n")
        return info

    def summary(self):
        return dict(
            started=self.wall,
            seconds=round(time.monotonic() - self.start, 3),
            cost_estimate_cny=self.estimate / UNIT,
            peak_cny=self.spent / UNIT,
            outstanding_cny=self.held / UNIT,
            max_accounted_cny=(self.spent + self.held) / UNIT,
            calls=self.calls,
            unknown=self.unknown,
            tokens=self.totals.copy(),
        )

    def snapshot(self):
        atomic(self.folder / "ledger.json", self.summary())

    def offer(self, raw_bytes, desired, keep=0, *, minimum=1024):
        # The chat template adds message and tool framing beyond the text.
        # Use serialized UTF-8 bytes, not character or approximate token counts.
        bound = raw_bytes + 8192
        cap = min(
            desired, (self.available - keep - bound * 200) // 800, 1048576 - bound
        )
        if cap < minimum or self.left <= 120:
            raise Stop("budget" if self.left > 120 else "time")
        return cap, bound * 200 + cap * 800

    def hold(self, value):
        if not 0 < value <= self.available:
            raise Stop("budget")
        self.held += value
        self.snapshot()

    def close(self, reserved, usage, start, end):
        high = price(usage)
        if high > reserved or reserved > self.held:
            raise Stop("usage_bound_error")
        self.held -= reserved
        self.spent += high
        self.estimate += price(usage, peak_window(start, end))
        self.calls += 1
        self.totals["hit"] += usage["prompt_cache_hit_tokens"]
        self.totals["miss"] += usage["prompt_cache_miss_tokens"]
        self.totals["output"] += usage["completion_tokens"]
        self.totals["reasoning"] += (usage.get("completion_tokens_details") or {}).get(
            "reasoning_tokens", 0
        )
        self.snapshot()
