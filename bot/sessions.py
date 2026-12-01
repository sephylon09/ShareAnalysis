"""Extended trading sessions (simulating 23/5-style trading).

Each trading day D (from the exchange calendar) is one session:

    20:00 ET on the evening before D   overnight     (Alpaca free "overnight" feed, live)
    04:00 ET                           pre-market    (SIP feed, 15 min delayed on the free plan)
    09:30 ET                           regular       (IEX feed, live)
    16:00 ET                           after-hours   (SIP feed, 15 min delayed)
    20:00 ET                           session end   (17:00 on half days) -> everything is graded here

Monday's session starts Sunday 20:00 ET. Sessions are back to back on weekdays, so the bot trades around the clock
from Sunday evening to Friday 20:00 ET.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .timeutil import et_offset, iso

PHASES = ("overnight", "pre-market", "regular", "after-hours")


def et_to_utc(date: str, hhmm: str) -> datetime:
    """'2026-12-01', '09:30' or '0930' (US/Eastern wall clock) -> aware UTC datetime."""
    hhmm = hhmm.replace(":", "")
    y, m, d = (int(x) for x in date.split("-"))
    local = datetime(y, m, d, int(hhmm[:2]), int(hhmm[2:4]))
    off = et_offset(local.replace(tzinfo=timezone.utc) + timedelta(hours=5))
    return (local - off).replace(tzinfo=timezone.utc)


@dataclass
class Session:
    date: str  # the trading day this session belongs to
    start: datetime
    pre_open: datetime
    open: datetime
    close: datetime
    end: datetime

    @property
    def half_day(self) -> bool:
        return (self.close - self.open) < timedelta(hours=6)

    def phase(self, t: datetime) -> str:
        if t < self.start or t >= self.end:
            return "closed"
        if t < self.pre_open:
            return "overnight"
        if t < self.open:
            return "pre-market"
        if t < self.close:
            return "regular"
        return "after-hours"

    def to_dict(self) -> dict:
        return {"start": iso(self.start), "pre_open": iso(self.pre_open), "open": iso(self.open),
                "close": iso(self.close), "end": iso(self.end), "half_day": self.half_day}

    @classmethod
    def from_calendar_row(cls, row: dict) -> "Session":
        d = row["date"]
        prev = (datetime.strptime(d, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        return cls(
            date=d,
            start=et_to_utc(prev, "2000"),
            pre_open=et_to_utc(d, row.get("session_open") or "0400"),
            open=et_to_utc(d, row["open"]),
            close=et_to_utc(d, row["close"]),
            end=et_to_utc(d, row.get("session_close") or "2000"),
        )


# feed name -> (description shown on the dashboard)
FEED_LABELS = {
    "iex": "IEX live",
    "overnight": "overnight live",
    "delayed_sip": "SIP 15-min delayed (simulated 15 min behind)",
    "demo": "demo",
    "moomoo": "moomoo live",
}
