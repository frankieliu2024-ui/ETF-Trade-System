"""Session boundaries for the existing US cash/pre/post evidence lanes.

This does not add an overnight lane or change collection schedules.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
CALENDAR = Path("config/market/us_equity_session_calendar.json")
NY = ZoneInfo("America/New_York")
US_FRESHNESS_CHECK = "us_extended:live_freshness"
US_QUOTE_RECOVERY_SCOPE = "US_LIVE_QUOTE_ONLY"


@lru_cache(maxsize=4)
def load_calendar(path: Path) -> tuple | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if (raw["market"], raw["timezone"]) != ("US_EQUITY", NY.key):
            return None
        start, end = (date.fromisoformat(raw[key]) for key in ("coverage_start", "coverage_end"))
        closed, early = (frozenset(date.fromisoformat(v) for v in raw[key]) for key in ("closed_dates", "early_close_dates"))
        cash, post = (raw[key] for key in ("early_close_cash_minute_et", "early_close_extended_minute_et"))
        if start > end or closed & early or not all(start <= day <= end for day in closed | early):
            return None
        if not isinstance(cash, int) or not isinstance(post, int) or not 570 < cash < 960 or not cash < post <= 1200:
            return None
        return start, end, closed, early, cash, post
    except (OSError, ValueError, TypeError, KeyError):
        return None


def us_equity_phase(when: datetime, root: Path = ROOT) -> str:
    local = when.replace(tzinfo=NY) if when.tzinfo is None else when.astimezone(NY)
    session = load_calendar(root / CALENDAR)
    day = local.date()
    if local.weekday() >= 5:
        return "OFF_SESSION"
    if session is None or not session[0] <= day <= session[1]:
        return "UNKNOWN"
    _, _, closed, early, early_cash, early_post = session
    if day in closed:
        return "OFF_SESSION"
    cash, post = (early_cash, early_post) if day in early else (960, 1200)
    minute = local.hour * 60 + local.minute
    if 240 <= minute < 570:
        return "PRE_MARKET"
    if 570 <= minute < cash:
        return "REGULAR"
    if cash <= minute < post:
        return "POST_MARKET"
    return "OFF_SESSION"
