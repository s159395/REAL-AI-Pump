"""Time rules: the prop account's daily reset, entry windows and news blackouts.

Crypto perps trade around the clock, so there is no forced daily flatten by
default. Two clocks matter:

* the **trading day**, which starts at the prop firm's daily reset (default
  00:00 UTC). Daily loss limits and daily P&L are counted per trading day;
* the **session windows**, in ``session.timezone``, when new entries are
  allowed. Blackouts block entries (and optionally flatten) around news.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo


def parse_hhmm(s: str) -> time:
    s = str(s).strip()
    if s in ("24:00", "2400"):
        return time(23, 59, 59, 999999)
    hh, mm = s.split(":")
    return time(int(hh), int(mm))


@dataclass(frozen=True)
class Window:
    start: time
    end: time

    @staticmethod
    def parse(s: str) -> "Window":
        a, b = str(s).split("-")
        return Window(parse_hhmm(a), parse_hhmm(b))

    def contains(self, t: time) -> bool:
        if self.start <= self.end:
            return self.start <= t <= self.end
        return t >= self.start or t <= self.end  # wraps past midnight


@dataclass(frozen=True)
class Blackout:
    window: Window
    day: Optional[date] = None  # None = every day
    flatten: bool = False
    label: str = ""

    def active(self, local: datetime) -> bool:
        if self.day is not None and local.date() != self.day:
            return False
        return self.window.contains(local.time())


class Clock:
    def __init__(
        self,
        session_tz: str = "UTC",
        entry_windows: Optional[list[str]] = None,
        weekdays: Optional[list[int]] = None,
        blackouts: Optional[list[Blackout]] = None,
        day_tz: str = "UTC",
        day_reset: str = "00:00",
    ):
        self.tz = ZoneInfo(session_tz)
        self.windows = [Window.parse(w) for w in (entry_windows or ["00:00-24:00"])]
        self.weekdays = set(weekdays if weekdays is not None else range(7))
        self.blackouts = list(blackouts or [])
        self.day_tz = ZoneInfo(day_tz)
        self.day_reset = parse_hhmm(day_reset)

    @staticmethod
    def from_config(session: dict, prop: dict) -> "Clock":
        blackouts = []
        for b in session.get("blackouts", []) or []:
            d = b.get("date")
            blackouts.append(
                Blackout(
                    Window.parse(b["time"]),
                    date.fromisoformat(str(d)) if d else None,
                    bool(b.get("flatten", False)),
                    str(b.get("label", "")),
                )
            )
        return Clock(
            session_tz=session.get("timezone", "UTC"),
            entry_windows=session.get("entry_windows") or ["00:00-24:00"],
            weekdays=session.get("weekdays"),
            blackouts=blackouts,
            day_tz=prop.get("day_reset_timezone", "UTC"),
            day_reset=prop.get("day_reset_time", "00:00"),
        )

    def local(self, ts: datetime) -> datetime:
        return ts.astimezone(self.tz)

    def trading_day(self, ts: datetime) -> date:
        """The prop trading day ``ts`` belongs to (days start at the daily reset)."""
        lt = ts.astimezone(self.day_tz)
        if lt.time() >= self.day_reset:
            return lt.date()
        return lt.date() - timedelta(days=1)

    def blackout(self, now: datetime) -> Optional[Blackout]:
        lt = self.local(now)
        for b in self.blackouts:
            if b.active(lt):
                return b
        return None

    def must_flatten_for_news(self, now: datetime) -> Optional[Blackout]:
        b = self.blackout(now)
        return b if b is not None and b.flatten else None

    def can_enter(self, now: datetime) -> tuple[bool, str]:
        lt = self.local(now)
        if lt.weekday() not in self.weekdays:
            return False, "not a trading weekday"
        if not any(w.contains(lt.time()) for w in self.windows):
            return False, "outside entry windows"
        b = self.blackout(now)
        if b is not None:
            return False, f"news blackout {b.label}".strip()
        return True, ""
