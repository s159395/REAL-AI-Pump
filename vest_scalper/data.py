"""Bar data: CSV load/save, Vest kline parsing and a synthetic generator.

The synthetic generator only proves the software runs. Its results say nothing
about how a strategy performs in real markets: download real Vest data with
``python -m vest_scalper download`` before trusting any backtest.
"""

from __future__ import annotations

import csv
import math
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

from .models import Bar

ONE_MIN_MS = 60_000


def _ts(raw) -> datetime:
    s = str(raw).strip()
    try:
        x = float(s)
        if x > 1e12:
            x /= 1000.0
        return datetime.fromtimestamp(x, tz=timezone.utc)
    except ValueError:
        pass
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def load_csv(path: str | Path) -> list[Bar]:
    """Load 1-minute bars from a CSV with timestamp,open,high,low,close[,volume] columns.

    Timestamps (ISO-8601 or epoch seconds/milliseconds) mark the bar's OPEN;
    ones without an offset are read as UTC.
    """
    bars: dict[datetime, Bar] = {}
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames is None:
            raise ValueError(f"{path}: CSV has no header row")
        cols = {k.strip().lower(): k for k in reader.fieldnames}

        def col(*names: str) -> Optional[str]:
            for n in names:
                if n in cols:
                    return cols[n]
            return None

        c_ts = col("timestamp", "time", "datetime", "open_time", "ts", "date")
        c_o, c_h, c_l, c_c = col("open", "o"), col("high", "h"), col("low", "l"), col("close", "c")
        c_v = col("volume", "v", "vol")
        if not all((c_ts, c_o, c_h, c_l, c_c)):
            raise ValueError(f"{path}: need timestamp/open/high/low/close columns, got {reader.fieldnames}")
        for row in reader:
            try:
                ts = _ts(row[c_ts])
                bars[ts] = Bar(ts, float(row[c_o]), float(row[c_h]), float(row[c_l]), float(row[c_c]),
                               float(row[c_v]) if c_v and row.get(c_v) not in (None, "") else 0.0)
            except (ValueError, TypeError):
                continue
    return [bars[k] for k in sorted(bars)]


def save_csv(bars: Iterable[Bar], path: str | Path) -> int:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with p.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for b in bars:
            w.writerow([b.ts.isoformat(), f"{b.open:.10g}", f"{b.high:.10g}", f"{b.low:.10g}",
                        f"{b.close:.10g}", f"{b.volume:.10g}"])
            n += 1
    return n


def parse_kline_rows(rows: list, interval_ms: int = ONE_MIN_MS) -> list[Bar]:
    """Parse rows from Vest's GET /klines into bars, oldest first, de-duplicated.

    Two column orders have been seen: [openTime, o, h, l, c, volume, closeTime,
    quoteVolume, trades] (current) and [openTime, o, h, l, c, closeTime, volume,
    ...] (older). The close time is recognised as the timestamp-like column.
    Dict rows with open/high/low/close keys are accepted too.
    """
    out: dict[datetime, Bar] = {}
    for row in rows or []:
        try:
            if isinstance(row, dict):
                t = row.get("time", row.get("openTime", row.get("t")))
                o, h, l, c = (row.get(k, row.get(k[0])) for k in ("open", "high", "low", "close"))
                v = row.get("volume", row.get("v", 0))
            else:
                t, o, h, l, c = row[0], row[1], row[2], row[3], row[4]
                v = 0.0
                if len(row) > 6:
                    t_open = float(row[0])
                    a, b = float(row[5]), float(row[6])
                    # The close-time column is within one interval of the open time.
                    if abs(a - t_open) <= interval_ms and abs(b - t_open) > interval_ms:
                        v = b
                    else:
                        v = a
                elif len(row) > 5:
                    v = row[5]
            ts = _ts(t)
            out[ts] = Bar(ts, float(o), float(h), float(l), float(c), float(v or 0.0))
        except (ValueError, TypeError, IndexError):
            continue
    return [out[k] for k in sorted(out)]


def merge_streams(streams: dict[str, list[Bar]]) -> list[tuple[str, Bar]]:
    """Interleave several markets' bars in time order (ties broken by symbol)."""
    merged = [(b.ts, sym, b) for sym, bars in streams.items() for b in bars]
    merged.sort(key=lambda x: (x[0], x[1]))
    return [(sym, b) for _, sym, b in merged]


def generate_synthetic(start: datetime, days: int, price: float = 60000.0, seed: int = 7,
                       annual_vol: float = 0.6) -> list[Bar]:
    """24/7 random-walk 1-minute bars with volatility regimes and a daily vol cycle.

    For testing that the software runs. NOT market data.
    """
    rng = random.Random(seed)
    bars: list[Bar] = []
    t = start.replace(second=0, microsecond=0)
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    per_min = annual_vol / math.sqrt(365 * 24 * 60)
    regime = 1.0
    px = price
    for _ in range(days * 24 * 60):
        if rng.random() < 0.002:
            regime = rng.choice([0.5, 0.8, 1.0, 1.4, 2.0])
        hour = t.hour
        cycle = 1.3 if 13 <= hour < 21 else 0.7 if hour < 6 else 1.0
        sigma = per_min * regime * cycle
        o = px
        path = [o]
        for _ in range(4):
            path.append(path[-1] * math.exp(rng.gauss(0, sigma / 2)))
        c = path[-1]
        h = max(path) * (1 + abs(rng.gauss(0, sigma / 4)))
        lo = min(path) * (1 - abs(rng.gauss(0, sigma / 4)))
        vol = max(0.0, rng.lognormvariate(0, 0.6) * 10 * regime * cycle)
        bars.append(Bar(t, o, h, lo, c, vol))
        px = c
        t += timedelta(minutes=1)
    return bars
