from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


try:
    from us_equity_session import us_equity_phase
except ModuleNotFoundError:
    from scripts.us_equity_session import us_equity_phase


BEIJING = ZoneInfo("Asia/Shanghai")

MARKET_ZONES = {
    "CN": "Asia/Shanghai",
    "HK": "Asia/Hong_Kong",
    "TW": "Asia/Taipei",
    "US": "America/New_York",
    "JP": "Asia/Tokyo",
    "KR": "Asia/Seoul",
}

MARKET_NAMES = {
    "CN": "中国大陆",
    "HK": "中国香港",
    "TW": "中国台湾",
    "JP": "日本",
    "KR": "韩国",
    "US": "美国",
}

QUALITY_STATUS_CN = {"PASS": "数据可用", "DEGRADED": "数据受限", "FAILED": "当前不可用", "UNKNOWN": "状态待确认", "MISSING": "当前缺失"}
FRESHNESS_STATUS_CN = {"FRESH": "时点正常", "DEGRADED": "存在延迟", "STALE": "时点过旧", "SESSION_REFERENCE": "已结束交易时段参考", "PREVIOUS_SESSION_REFERENCE": "上一交易时段参考", "UNKNOWN": "时点待确认"}

DISPLAY_STATUS = {
    "CN": {
        "OPENING_AUCTION": "A股开盘前（集合竞价）",
        "REGULAR": "A股交易中",
        "MIDDAY_BREAK": "A股午间休市",
        "OFF_SESSION": "A股收盘",
    },
    "HK": {"PRE_OPEN": "港股开盘前", "REGULAR": "港股交易中", "MIDDAY_BREAK": "港股午间休市", "OFF_SESSION": "港股收盘"},
    "TW": {"PRE_OPEN": "台股开盘前", "REGULAR": "台股交易中", "OFF_SESSION": "台股收盘"},
    "JP": {"PRE_OPEN": "日股开盘前", "REGULAR": "日股交易中", "MIDDAY_BREAK": "日股午间休市", "OFF_SESSION": "日股收盘"},
    "KR": {"PRE_OPEN": "韩股开盘前", "REGULAR": "韩股交易中", "POST_MARKET": "韩股盘后（仅合资格股票）", "OFF_SESSION": "韩股收盘"},
    "US": {
        "PRE_MARKET": "美股盘前",
        "REGULAR": "美股交易中",
        "POST_MARKET": "美股盘后",
        "OFF_SESSION": "美股休市中",
    },
}


@dataclass
class MarketQuoteRoute:
    market: str
    phase: str
    source_priority: list[str]
    semantic_rule: str
    market_status_cn: str


def _as_local(now: datetime, market: str) -> datetime:
    if now.tzinfo is None:
        now = now.replace(tzinfo=BEIJING)
    return now.astimezone(ZoneInfo(MARKET_ZONES[market]))


def _minute(local: datetime) -> int:
    return local.hour * 60 + local.minute


def _in_window(value: int, start: int, end: int) -> bool:
    return start <= value < end


def market_phase(market: str, now: datetime | None = None, *, object_type: str = "INDEX") -> str:
    """Return internal phase; user-facing code must use display_market_status()."""
    if market not in MARKET_ZONES:
        return "UNKNOWN"
    local = _as_local(now or datetime.now(BEIJING), market)
    if local.weekday() >= 5:
        return "OFF_SESSION"

    minute = _minute(local)
    if market == "CN":
        if _in_window(minute, 9 * 60 + 15, 9 * 60 + 30):
            return "OPENING_AUCTION"
        if _in_window(minute, 9 * 60 + 30, 11 * 60 + 30) or _in_window(minute, 13 * 60, 15 * 60):
            return "REGULAR"
        if _in_window(minute, 11 * 60 + 30, 13 * 60):
            return "MIDDAY_BREAK"
        return "OFF_SESSION"

    if market == "HK":
        if _in_window(minute, 9 * 60 + 30, 12 * 60) or _in_window(minute, 13 * 60, 16 * 60):
            return "REGULAR"
        if _in_window(minute, 12 * 60, 13 * 60):
            return "MIDDAY_BREAK"
        return "PRE_OPEN" if minute < 9 * 60 + 30 else "OFF_SESSION"
    if market == "TW":
        return "REGULAR" if _in_window(minute, 9 * 60, 13 * 60 + 30) else ("PRE_OPEN" if minute < 9 * 60 else "OFF_SESSION")
    if market == "JP":
        if _in_window(minute, 9 * 60, 11 * 60 + 30) or _in_window(minute, 12 * 60 + 30, 15 * 60 + 30):
            return "REGULAR"
        if _in_window(minute, 11 * 60 + 30, 12 * 60 + 30):
            return "MIDDAY_BREAK"
        return "PRE_OPEN" if minute < 9 * 60 else "OFF_SESSION"
    if market == "KR":
        if _in_window(minute, 9 * 60, 15 * 60 + 30):
            return "REGULAR"
        if object_type == "STOCK" and _in_window(minute, 16 * 60, 20 * 60):
            return "POST_MARKET"
        return "PRE_OPEN" if minute < 9 * 60 else "OFF_SESSION"
    if market == "US":
        return us_equity_phase(local)
    return "UNKNOWN"


def display_market_status(market: str, phase: str) -> str:
    return DISPLAY_STATUS.get(market, {}).get(phase, "市场状态未知")


def route(market: str, phase: str | None = None, now: datetime | None = None, *, object_type: str = "INDEX") -> MarketQuoteRoute:
    resolved = phase or market_phase(market, now, object_type=object_type)
    if market == "US":
        if resolved == "REGULAR":
            sources = ["overseas_context", "realtime_snapshot"]
            rule = "返回正式现金盘最新实时行情"
        elif resolved in {"PRE_MARKET", "POST_MARKET"}:
            sources = ["us_extended_hours_context", "overseas_context"]
            rule = "返回扩展时段行情，并保留最近正式收盘作为基准"
        else:
            sources = ["overseas_context", "us_extended_hours_context"]
            rule = "返回最近正式收盘行情"
    else:
        sources = ["overseas_context", "market_snapshot", "market_archive"]
        rule = "按对象所在市场阶段返回最新有效行情；休市/开盘前使用最近正式收盘"
    return MarketQuoteRoute(market, resolved, sources, rule, display_market_status(market, resolved))


def _read_json(root: Path, relative: str, fallback: Any) -> Any:
    try:
        return json.loads((root / relative).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return fallback


def _first_value(*values: Any) -> Any:
    for value in values:
        if value not in (None, "", [], {}):
            return value
    return None


def _latest_as_of_beijing(raw: Any) -> str:
    """Return a dynamic record timestamp without assuming latest is object-shaped."""
    latest = raw.get("latest") if isinstance(raw, dict) else None
    if not isinstance(latest, dict):
        return ""
    return str(latest.get("as_of_beijing") or "")


def _beijing_time(value: Any) -> str:
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(BEIJING).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        return str(value)


def _freshness(timestamp: str, now: datetime, policy: dict[str, Any] | None = None) -> str:
    if not timestamp:
        return "UNKNOWN"
    try:
        dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = max(0, int((now.astimezone(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds()))
    except (TypeError, ValueError):
        return "UNKNOWN"
    policy = policy or {}
    fresh_limit = int(policy.get("fresh_max_age_seconds", 900))
    degraded_limit = int(policy.get("degraded_max_age_seconds", 1500))
    return "FRESH" if age <= fresh_limit else ("DEGRADED" if age <= degraded_limit else "STALE")


def _parse_timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def evaluate_interactive_decision_freshness(current: dict[str, Any], request_time: datetime,
                                            now: datetime, policy: dict[str, Any]) -> dict[str, Any]:
    """Keep quality PASS separate from the stricter intraday decision freshness gate."""
    cfg = policy.get("interactive_decision_freshness") or {}
    preferred = int(cfg.get("preferred_max_age_seconds", 300))
    fallback = int(cfg.get("fallback_max_age_seconds", 900))
    freshness = current.get("data_freshness") or {}
    captured = _parse_timestamp(current.get("captured_at") or freshness.get("captured_at_beijing"))
    provider = _parse_timestamp(current.get("provider_as_of") or freshness.get("provider_as_of"))
    effective = min([x for x in (captured, provider) if x], default=None)
    age = None if effective is None else max(0, int((now.astimezone(timezone.utc) - effective).total_seconds()))
    post_request = bool(effective and effective >= request_time.astimezone(timezone.utc))
    quality = str(current.get("quality_status") or freshness.get("quality_status") or "UNKNOWN").upper()
    direct = quality == "PASS" and age is not None and age <= preferred and post_request
    fallback_allowed = quality == "PASS" and age is not None and age <= fallback
    return {"status": "DIRECT" if direct else ("DEGRADED" if fallback_allowed else "REFRESH_REQUIRED"),
            "quality_status": quality, "captured_at": captured.isoformat() if captured else "",
            "provider_as_of": provider.isoformat() if provider else "", "effective_as_of": effective.isoformat() if effective else "",
            "request_time": request_time.astimezone(timezone.utc).isoformat(), "age_seconds": age,
            "post_request": post_request, "preferred_max_age_seconds": preferred,
            "fallback_max_age_seconds": fallback, "formal_decision_allowed": direct,
            "refresh_required": not direct, "fallback_allowed": fallback_allowed,
            "reason": "CURRENT quality PASS does not override decision freshness; query-time refresh required" if not direct else "CURRENT is fresh after request"}


def resolve_a_share_request_pit_reference(root: Path, current: dict[str, Any], request_time: datetime, now: datetime) -> dict[str, Any]:
    """Resolve request-scoped A-share PIT when the exchange is not producing a new trade."""
    local = now.astimezone(BEIJING)
    calendar = _read_json(root, "config/market/a_share_trading_calendar_2026.json", {})
    date_text = local.date().isoformat()
    covered = bool(calendar.get("coverage_start") <= date_text <= calendar.get("coverage_end")) if calendar.get("coverage_start") and calendar.get("coverage_end") else True
    trading_day = covered and local.weekday() < 5 and date_text not in set(calendar.get("closed_dates") or [])
    phase = market_phase("CN", now=local) if trading_day else "OFF_SESSION"
    quality = str(current.get("quality_status") or (current.get("data_freshness") or {}).get("quality_status") or (current.get("data_freshness") or {}).get("status") or "UNKNOWN").upper()
    node = str(current.get("latest_valid_node") or current.get("node") or "").lower()
    captured = _parse_timestamp(current.get("captured_at") or (current.get("data_freshness") or {}).get("captured_at_beijing"))
    request_utc = request_time.astimezone(timezone.utc)
    if quality != "PASS":
        return {"resolved": False, "phase": phase, "mode": "NONE", "reason": "canonical A-share reference quality is not PASS"}
    if phase == "MIDDAY_BREAK":
        resolved = node == "1130" and bool(captured and captured >= request_utc)
        return {"resolved": resolved, "phase": phase, "mode": "MIDDAY_REQUEST_BOUND_REFERENCE", "reason": "11:30 canonical reference re-observed after request" if resolved else "midday reference is not request-bound"}
    if phase == "OFF_SESSION":
        resolved = node == "close"
        return {"resolved": resolved, "phase": phase, "mode": "CLOSED_SESSION_CANONICAL_REUSE", "reason": "closed A-share session legally reuses latest canonical close" if resolved else "latest canonical A-share fact is not a close"}
    return {"resolved": False, "phase": phase, "mode": "ACTIVE_SESSION", "reason": "active A-share session requires post-request market fact"}


def _market_for_overseas(key: str, record: dict[str, Any]) -> str:
    timezone_name = str(record.get("market_timezone") or "")
    if timezone_name == "America/New_York" or key in {"NDX", "SOX"}:
        return "US"
    if timezone_name == "Asia/Hong_Kong" or key == "HSTECH":
        return "HK"
    if timezone_name == "Asia/Taipei" or key == "TWII":
        return "TW"
    if timezone_name == "Asia/Tokyo" or key == "N225":
        return "JP"
    if timezone_name == "Asia/Seoul" or key == "KOSPI":
        return "KR"
    return "UNKNOWN"



def _object_type_for_market(key: str, record: dict[str, Any]) -> str:
    """Classify only enough to enforce KRX's object-scoped After Market boundary."""
    if str(key).upper() == "KOSPI" or str(record.get("reference_role") or "").upper().endswith("INDEX"):
        return "INDEX"
    if str(key).upper().endswith(".KS"):
        return "STOCK"
    return str(record.get("asset_class") or "INDEX").upper()

def _row_quote(row: dict[str, Any], market: str, route_info: MarketQuoteRoute, now: datetime, policy: dict[str, Any] | None = None) -> dict[str, Any]:
    timestamp = _first_value(row.get("as_of_beijing"), row.get("provider_timestamp"), row.get("captured_at_beijing"), row.get("captured_at"))
    price = _first_value(row.get("latest"), row.get("last"), row.get("latest_price"), row.get("close"), row.get("price"))
    if isinstance(price, dict):
        timestamp = _first_value(price.get("as_of_beijing"), price.get("provider_timestamp"), timestamp)
        price = _first_value(price.get("close"), price.get("last"), price.get("price"))
    name = str(_first_value(row.get("name"), row.get("display_name"), row.get("security_name"), "") or "")
    symbol = str(_first_value(row.get("symbol"), row.get("code"), row.get("thscode"), "") or "")
    source = str(_first_value(row.get("provider_used"), row.get("provider"), row.get("source"), "") or "")
    freshness = _freshness(_beijing_time(timestamp), now, policy)
    if market == "CN" and route_info.phase == "MIDDAY_BREAK":
        reported = str(row.get("freshness_status") or "").upper()
        if reported in {"UNKNOWN", "SESSION_REFERENCE"}:
            freshness = reported
        elif str(row.get("market_phase") or "").upper() == "MIDDAY_BREAK":
            # Older frozen lunch rows could label a provider observation FRESH.
            freshness = "UNKNOWN"
    if market == "US":
        reported = str(row.get("freshness_status") or "").upper()
        if reported in {"STALE", "UNKNOWN", "MISSING", "SESSION_REFERENCE", "PREVIOUS_SESSION_REFERENCE"}:
            freshness = reported
        elif reported == "DEGRADED" and freshness == "FRESH":
            freshness = "DEGRADED"
    return {
        "market": market,
        "market_name": MARKET_NAMES.get(market, "未知市场"),
        "symbol": symbol,
        "name": name,
        "latest_price": price,
        "open": _first_value(row.get("open"), row.get("open_price")),
        "high": _first_value(row.get("high"), row.get("high_price")),
        "low": _first_value(row.get("low"), row.get("low_price")),
        "prev_close": _first_value(row.get("prev_close"), row.get("pre_close"), row.get("previous_close")),
        "volume": _first_value(row.get("volume"), row.get("volume_raw")),
        "amount": _first_value(row.get("amount"), row.get("turnover"), row.get("turnover_amount")),
        "turnover": _first_value(row.get("turnover"), row.get("amount"), row.get("turnover_amount")),
        "data_time_beijing": _beijing_time(timestamp),
        "data_time_local": str(_first_value(row.get("as_of_local"), row.get("provider_timestamp_local"), "") or ""),
        "market_phase": route_info.phase,
        "market_status_cn": route_info.market_status_cn,
        "data_nature_cn": (
            "实时交易行情" if route_info.phase == "REGULAR" else
            ("午间报价参考（有效市场时点未确认）" if freshness == "UNKNOWN" else "午间休市期间的上午最新有效行情") if route_info.phase == "MIDDAY_BREAK" else
            "盘前行情（附最近正式收盘基准）" if route_info.phase == "PRE_MARKET" else
            "盘后行情（附当日正式收盘）" if route_info.phase == "POST_MARKET" else
            "最近正式收盘行情"
        ),
        "source": source or "state_context",
        "freshness": freshness,
        "freshness_cn": FRESHNESS_STATUS_CN.get(freshness, "时点待确认"),
        "quality_status": str(row.get("quality_status") or row.get("status") or "UNKNOWN").upper(),
        "quality_status_cn": QUALITY_STATUS_CN.get(str(row.get("quality_status") or row.get("status") or "UNKNOWN").upper(), "状态待确认"),
        "direct_quote": not bool(row.get("proxy") or row.get("is_proxy") or row.get("reference_role", "").endswith("PROXY")),
        "route_rule": route_info.semantic_rule,
    }


def _latest_overseas_record(key: str, market: str, phase: str, overseas: dict, extended: dict) -> dict[str, Any] | None:
    record = (overseas.get("objects") or {}).get(key)
    proxy_key = {"NDX": "QQQ", "SOX": "SOXX"}.get(key, key)
    extended_record = (extended.get("objects") or {}).get(proxy_key)
    if market == "US" and phase in {"PRE_MARKET", "POST_MARKET"} and extended_record:
        return {**extended_record, "symbol": key, "name": (record or {}).get("name", key), "reference_role": "EXTENDED_HOURS_PROXY"}
    return record or extended_record


def _query_refresh_needed(root: Path, symbols: list[str], now: datetime, policy: dict[str, Any]) -> bool:
    preference = policy.get("query_time_refresh_preference") or {}
    threshold = int(preference.get("active_market_max_age_seconds", 300))
    requested = {str(x).upper() for x in symbols if str(x).strip()}
    current = _read_json(root, "data/state/CURRENT.json", {})
    snapshot = _read_json(root, str(current.get("latest_snapshot") or ""), {})
    candidates: list[tuple[str, str]] = []
    for row in snapshot.get("rows") or []:
        candidates.append((str(row.get("symbol") or "").upper(), str(row.get("as_of_beijing") or row.get("captured_at_beijing") or "")))
    overseas = _read_json(root, "data/state/overseas_context.json", {})
    extended = _read_json(root, "data/state/us_extended_hours_context.json", {})
    for key, raw in (overseas.get("objects") or {}).items():
        candidates.append((str(key).upper(), _latest_as_of_beijing(raw)))
    for key, raw in (extended.get("objects") or {}).items():
        candidates.append((str(key).upper(), _latest_as_of_beijing(raw)))
    if requested:
        candidates = [x for x in candidates if x[0] in requested]
    if not candidates:
        return True
    for symbol, timestamp in candidates:
        market = "CN" if symbol.isdigit() else ("US" if symbol in {"NDX", "SOX", "QQQ", "SOXX"} else _market_for_overseas(symbol, {}))
        phase = market_phase(market, now=now, object_type=_object_type_for_market(symbol, {}))
        if phase in {"REGULAR", "OPENING_AUCTION", "PRE_MARKET", "POST_MARKET"}:
            if not timestamp:
                return True
            try:
                dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if (now.astimezone(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds() > threshold:
                    return True
            except ValueError:
                return True
    return False


def _active_non_cn_refresh_symbols(overseas: dict[str, Any], extended: dict[str, Any], now: datetime) -> list[str]:
    symbols: list[str] = []
    for key, raw in (overseas.get("objects") or {}).items():
        record = raw if isinstance(raw, dict) else {}
        market = _market_for_overseas(str(key), record)
        if market != "UNKNOWN" and market_phase(market, now=now, object_type=_object_type_for_market(str(key), record)) in {"REGULAR", "OPENING_AUCTION", "PRE_MARKET", "POST_MARKET"}:
            symbols.append(str(key).upper())
    for key in (extended.get("objects") or {}):
        if market_phase("US", now=now) in {"REGULAR", "PRE_MARKET", "POST_MARKET"}:
            symbols.append(str(key).upper())
    return list(dict.fromkeys(symbols))


def build_market_quote_context(root: Path | str, now: datetime | None = None, *, force_refresh: bool = False, requested_symbols: list[str] | None = None, decision_request_time: datetime | None = None) -> dict[str, Any]:
    """Build the routed quote view; explicit query-time requests call providers before state fallback."""
    root = Path(root)
    query_time = now or datetime.now(BEIJING)
    if query_time.tzinfo is None:
        query_time = query_time.replace(tzinfo=BEIJING)
    current = _read_json(root, "data/state/CURRENT.json", {})
    policy = _read_json(root, "config/runtime_policy.json", {})
    snapshot = _read_json(root, str(current.get("latest_snapshot") or ""), {})
    overseas = _read_json(root, "data/state/overseas_context.json", {})
    extended = _read_json(root, "data/state/us_extended_hours_context.json", {})
    quotes: list[dict[str, Any]] = []

    explicit_symbols = [str(x).strip() for x in (requested_symbols or []) if str(x).strip()]
    has_decision_request = decision_request_time is not None
    decision_request_time = decision_request_time or query_time
    decision_freshness = evaluate_interactive_decision_freshness(current, decision_request_time, query_time, policy)
    reference_resolution = resolve_a_share_request_pit_reference(root, current, decision_request_time, query_time) if has_decision_request else {"resolved": False, "mode": "NONE", "phase": market_phase("CN", now=query_time)}
    if has_decision_request and reference_resolution["resolved"]:
        # Existing downstream resolved_post_request means request-scoped PIT is
        # legally resolved; a closed exchange need not print a new trade.
        decision_freshness["resolved_post_request"] = True
        decision_freshness["formal_decision_allowed"] = True
        decision_freshness["refresh_required"] = False
        decision_freshness["status"] = "DIRECT"
        decision_freshness["request_scoped_resolution_mode"] = reference_resolution["mode"]
        decision_freshness["request_scoped_resolution_reason"] = reference_resolution["reason"]
        decision_freshness["a_share_market_phase"] = reference_resolution["phase"]
    # Active markets still refresh independently when A-share is resolved by a
    # closed-session reference. On an A-share holiday/off-session, do not turn
    # wall-clock CN hours into a synthetic active-market refresh requirement.
    has_usable_post_request_current = has_decision_request and decision_freshness["formal_decision_allowed"]
    refresh_symbols = list(explicit_symbols)
    if has_decision_request and reference_resolution["resolved"]:
        refresh_symbols = [x for x in refresh_symbols if not str(x).split(".")[0].isdigit()]
        if not refresh_symbols:
            refresh_symbols = _active_non_cn_refresh_symbols(overseas, extended, query_time)
    active_market_refresh_needed = _query_refresh_needed(root, refresh_symbols, query_time, policy) if refresh_symbols else False
    should_refresh = (
        (force_refresh and not has_decision_request)
        or (has_decision_request and (not has_usable_post_request_current or active_market_refresh_needed))
    ) and (bool(refresh_symbols) or active_market_refresh_needed or (has_decision_request and not has_usable_post_request_current) or decision_freshness["refresh_required"])
    if should_refresh:
        try:
            from scripts.query_time_market_refresh import refresh_market_quotes
        except ModuleNotFoundError:
            from query_time_market_refresh import refresh_market_quotes
        refreshed = refresh_market_quotes(root, refresh_symbols, query_time)
        for quote in refreshed.get("quotes", []):
            if isinstance(quote, dict):
                quotes.append(quote)
        refresh_failures = refreshed.get("failures", [])
        refreshed_symbols = {str(x.get("symbol", "")).upper() for x in refreshed.get("quotes", []) if isinstance(x, dict)}
        resolved = [q for q in refreshed.get("quotes", []) if isinstance(q, dict) and str(q.get("quality_status", "PASS")).upper() == "PASS"]
        resolved_times = [_parse_timestamp(q.get("data_time_beijing") or q.get("as_of_beijing")) for q in resolved]
        resolved_times = [x for x in resolved_times if x]
        if resolved_times:
            resolved_at = max(resolved_times)
            decision_freshness["resolved_as_of"] = resolved_at.isoformat()
            refreshed_post_request = resolved_at >= decision_request_time.astimezone(timezone.utc)
            # A closed A-share session is already request-scoped resolved by the
            # canonical close.  Independent active overseas refreshes enrich
            # evidence but must not revoke that CN PIT qualification merely
            # because their latest provider timestamp predates the parent by a
            # few seconds. Active-session requests still require a genuinely
            # post-request refreshed fact.
            if not reference_resolution.get("resolved"):
                decision_freshness["resolved_post_request"] = refreshed_post_request
                decision_freshness["formal_decision_allowed"] = bool(
                    refreshed_post_request
                    and max(0, int((query_time.astimezone(timezone.utc) - resolved_at).total_seconds()))
                    <= decision_freshness["preferred_max_age_seconds"]
                )
                decision_freshness["status"] = "DIRECT" if decision_freshness["formal_decision_allowed"] else "REFRESH_REQUIRED"
    else:
        refresh_failures = []
        refreshed_symbols = set()

    for row in snapshot.get("rows") or []:
        if str(row.get("symbol", "")).upper() in refreshed_symbols:
            continue
        if not isinstance(row, dict):
            continue
        asset_class = str(row.get("asset_class") or "").upper()
        if asset_class in {"ETF", "A_SHARE_INDEX", "STOCK"}:
            market = "CN"
            info = route("CN", now=query_time)
            quotes.append(_row_quote(row, market, info, query_time, policy))

    for key, raw in (overseas.get("objects") or {}).items():
        if str(key).upper() in refreshed_symbols:
            continue
        if not isinstance(raw, dict):
            continue
        market = _market_for_overseas(str(key), raw)
        if market == "UNKNOWN":
            continue
        info = route(market, now=query_time, object_type=_object_type_for_market(str(key), raw))
        selected = _latest_overseas_record(str(key), market, info.phase, overseas, extended)
        if selected:
            quote = _row_quote({**selected, "symbol": str(selected.get("symbol") or key)}, market, info, query_time, policy)
            quotes.append(quote)

    return {
        "generated_at_beijing": query_time.astimezone(BEIJING).isoformat(timespec="seconds"),
        "refresh_mode": "QUERY_TIME_IMMEDIATE_REFRESH" if should_refresh else "CACHED_STATE",
        "refresh_failures": refresh_failures,
        "decision_freshness": decision_freshness,
        "route_version": "V1.1",
        "query_entry": "market_quote_router",
        "quotes": quotes,
        "markets": {market: {"phase": market_phase(market, query_time), "market_status_cn": display_market_status(market, market_phase(market, query_time))} for market in MARKET_ZONES},
        "selection_rule": "显式查询时先调用当前provider；补采失败的对象才回退最近有效状态。交易中返回最新实时；盘前返回盘前行情并附最近正式收盘；盘后返回盘后行情并附当日正式收盘；休市返回最近正式收盘。",
        "user_display_rule": "用户展示只使用中文市场状态和数据性质，不直接输出内部英文状态码。",
        "decision_boundary": "路由只提供事实与时点，不生成风险许可、Trial、Confirm、金额、卖出或其他交易动作。",
        "source_state_paths": ["data/state/CURRENT.json", "data/state/overseas_context.json", "data/state/us_extended_hours_context.json"],
    }



# Scheduled candidate enrichment shares this router, not a second Discovery
# or standalone quote task. Identity and price fitness are closed here.
def _strict_market_time(value):
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp.astimezone(BEIJING) if stamp.tzinfo else None
    except (TypeError, ValueError):
        return None


def _snapshot_sha(snapshot):
    import hashlib
    return hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _cn_continuous(stamp):
    from datetime import time
    if stamp is None:
        return False
    t = stamp.astimezone(BEIJING).time()
    return time(9,30) <= t < time(11,30) or time(13,0) <= t < time(14,57)


def _valid_price_fields(row, *, require_complete=False):
    """A positive direct price is distinct from optional auxiliary fields."""
    import math
    fields={}
    for key in ("close","open","high","low","prev_close","volume","amount"):
        value=row.get(key)
        if value is None or value=="":
            if key=="close" or require_complete:return False
            continue
        try:value=float(value)
        except (TypeError,ValueError):return False
        if not math.isfinite(value) or value<=0:return False
        fields[key]=value
    p=fields["close"];o=fields.get("open",p);h=fields.get("high");l=fields.get("low")
    return (h is None or h>=max(p,o)) and (l is None or l<=min(p,o))


def _cn_code6(value):
    code = str(value or "").upper().replace(".SH","").replace(".SZ","")
    return code if len(code)==6 and code.isdigit() else ""


def _formal_quote_fitness(executable):
    return {"object_fact":True, "observation_evaluation":True,
            "capital_candidate_evaluation":True, "executable_price":bool(executable),
            "trade_amount_or_shares":bool(executable)}


def build_scheduled_discovery_quote_context(root, snapshot, *, snapshot_path, snapshot_identity, candidate_codes,
                                              now=None, allow_refresh=True):
    """Bind object-specific formal quotes to the exact scheduled node.

    No candidate spot is consumed. Canonical snapshot rows and a separately
    verified terminal close packet are read first. Missing candidate symbols
    get at most one bounded primary direct acquisition each. A late capture
    can be an effective 15:00 close reference, never a live execution quote.
    The caller controls persistence; isolated historical replay can disable IO.
    """
    from concurrent.futures import ThreadPoolExecutor
    from datetime import time
    try:
        from fixed_ratio_position_metrics import risk_quote_evidence
        from discovery_history_maintenance import archive, verified_packet, sessions
        from tencent_quote import fetch_tencent_quotes
    except ModuleNotFoundError:
        from scripts.fixed_ratio_position_metrics import risk_quote_evidence
        from scripts.discovery_history_maintenance import archive, verified_packet, sessions
        from scripts.tencent_quote import fetch_tencent_quotes
    root=Path(root)
    fixed_clock = now is not None
    def clock():
        return now.astimezone(BEIJING) if fixed_clock else datetime.now(BEIJING)
    observed=clock()
    codes=list(dict.fromkeys(code for value in candidate_codes if (code:=_cn_code6(value))))
    day=str(snapshot.get("market_date") or "")
    node=str(snapshot.get("node") or "").lower()
    capture=_strict_market_time(snapshot.get("captured_at_beijing"))
    effective_close=_strict_market_time(snapshot.get("effective_market_time_beijing"))
    close=(node in {"close","1500"} and snapshot.get("planned_time")=="15:00"
           and effective_close is not None and effective_close.date().isoformat()==day
           and effective_close.time()==time(15))
    midday=node in {"midday","1130"}
    live=node in {"open","live"} and _cn_continuous(observed)
    policy=_read_json(root,"config/runtime_policy.json",{})
    fresh=int(policy.get("fresh_max_age_seconds",900))
    path=Path(str(snapshot_path or ""))
    bound=(path.parent==Path("data/market/snapshots") and path.suffix==".json"
           and capture is not None and capture<=observed and capture.date().isoformat()==day
           and observed.date().isoformat()==day and day in sessions(root)
           and snapshot.get("quality_status") in {"PASS","DEGRADED"}
           and snapshot_identity==_snapshot_sha(snapshot)
           and _snapshot_sha(_read_json(root,str(path),{}))==snapshot_identity)
    result={"query_entry":"market_quote_router","refresh_mode":"SCHEDULED_DISCOVERY_SAME_NODE",
            "source_snapshot_identity":snapshot_identity,"source_snapshot_path":str(snapshot_path),
            "candidate_quote_binding":{"market_date":day,"node":node,"source_snapshot_identity":snapshot_identity,
                "source_snapshot_path":str(snapshot_path),"snapshot_captured_at_beijing":snapshot.get("captured_at_beijing"),
                "status":"VERIFIED" if bound else "INVALID"},
            "requested_symbols":codes,"quotes":[],"refresh_failures":[],
            "generated_at_beijing":observed.isoformat(timespec="seconds")}
    if not bound:
        result["refresh_failures"]=[{"symbol":code,"error":"EXACT_SCHEDULED_NODE_BINDING_INVALID"} for code in codes]
        return result
    resolved={}
    def quote_for(row,code,effective,provider_at,receipt,executable,source_path,source_sha,route_kind):
        # All three independent time concepts are returned. Quoted execution
        # price is legal only during the actual continuous phase.
        if not (effective and provider_at and receipt and effective<=provider_at<=receipt<=clock()):
            return None
        if effective.date().isoformat()!=day or provider_at.date().isoformat()!=day:
            return None
        if executable and (not _cn_continuous(effective) or not _cn_continuous(receipt)
                           or (receipt-effective).total_seconds()>fresh):
            return None
        if not _valid_price_fields(row,require_complete=route_kind=="VERIFIED_DAILY_CLOSE_PACKET") or row.get("tradable") is False or str(row.get("trading_status") or "").upper() in {"SUSPENDED","HALTED"}:
            return None
        info=route("CN",now=receipt)
        q=_row_quote({**row,"symbol":code,"as_of_beijing":effective.isoformat()}, "CN",info,receipt,policy)
        q.update({"quality_status":"PASS","freshness":"FRESH" if executable else "SESSION_REFERENCE",
                  "freshness_cn":FRESHNESS_STATUS_CN["FRESH" if executable else "SESSION_REFERENCE"],
                  "market_phase":info.phase,"data_time_beijing":effective.isoformat(timespec="seconds"),
                  "data_nature_cn":"已核实连续交易行情" if executable else "已核实本日已结束交易时段参考",
                  "provider_observed_at_beijing":provider_at.isoformat(timespec="seconds"),
                  "quote_observed_at_beijing":receipt.isoformat(timespec="seconds"),
                  "provider_timestamp_ms":row.get("provider_timestamp_ms"),
                  "provider_symbol":row.get("provider_symbol"),
                  "bound_snapshot_identity":snapshot_identity,"bound_snapshot_path":str(path),
                  "source_snapshot_identity":source_sha,"source_snapshot_path":source_path,
                  "quote_source_binding":route_kind,"evidence_fitness":_formal_quote_fitness(executable),
                  "price_quality_status":"PASS",
                  "optional_quote_field_coverage":{"missing_fields":[key for key in ("open","high","low","prev_close","volume","amount") if row.get(key) in (None,"")],
                     "scope":"Missing auxiliary fields remain unavailable; they do not erase an independently verified legal direct price."}})
        return q
    by_code={_cn_code6(r.get("symbol") or r.get("code")):r for r in snapshot.get("rows") or []
             if isinstance(r,dict) and str(r.get("asset_class") or "").upper()=="ETF"}
    for code in codes:
        row=by_code.get(code)
        if not row:continue
        proof=risk_quote_evidence(row,snapshot,fresh_max_age_seconds=fresh)
        t=_strict_market_time(proof.get("effective_as_of"))
        provider_at=_strict_market_time(row.get("as_of_beijing"))
        receipt=_strict_market_time(row.get("provider_observed_at_beijing") or row.get("captured_at_beijing") or snapshot.get("captured_at_beijing"))
        executable=bool(live and proof.get("reason")=="VERIFIED_CONTINUOUS_QUOTE"
                        and t and (observed-t).total_seconds()<=fresh)
        reference=bool(close and proof.get("reason")=="VERIFIED_SESSION_CLOSE" or midday and proof.get("reason")=="VERIFIED_MORNING_REFERENCE")
        if proof.get("eligible") and (executable or reference):
            q=quote_for(row, code, t, provider_at, receipt, executable, str(path), snapshot_identity,"EXACT_CANONICAL_SNAPSHOT_ROW")
            if q:resolved[code]=q
    # The broad daily archive is an independently bound raw provider packet,
    # not the candidate's discovery spot. Its own source snapshot must verify;
    # the present snapshot must independently prove the same terminal session.
    if close:
        raw_packet=(archive(root,day).get("broad_close_reference") or {})
        packet=verified_packet(root,day,raw_packet)
        packet_at=_strict_market_time(packet.get("source_snapshot_as_of_beijing"))
        if packet_at is not None and effective_close<=packet_at<=capture:
            source_path="data/market/snapshots/"+packet_at.strftime("%Y-%m-%d_%H%M%S.json")
            for code in codes:
                if code in resolved:continue
                bar=(packet.get("bars") or {}).get(code)
                if not bar:continue
                provider_at=_strict_market_time(bar.get("provider_observed_quote_time_beijing"))
                # Prior same-day verified capture may postdate its own core
                # snapshot by seconds, but cannot arrive after current binding.
                if not provider_at or not effective_close <= provider_at <= capture:continue
                row={**bar,"provider":"tencent_qq","provider_symbol":("sh" if code.startswith("5") else "sz")+code,
                     "quality_status":"PASS","tradable":True}
                q=quote_for(row,code,effective_close,provider_at,provider_at,False,source_path,
                            packet.get("source_snapshot_digest"),"VERIFIED_DAILY_CLOSE_PACKET")
                if q:resolved[code]=q
    missing=[code for code in codes if code not in resolved]
    # Bounded independent direct reads within the existing router. A single
    # malformed/missing provider row cannot discard any other candidate.
    # Exactly one request per unresolved symbol, no per-symbol retry or new job.
    budget=min(24,len(missing))
    attempted=0
    def collect(code):
        thscode=f"{code}.SH" if code.startswith("5") else f"{code}.SZ"
        try:
            raw=fetch_tencent_quotes([thscode],timeout=5)[thscode]
            receipt=clock()
            stamp=datetime.fromtimestamp(float(raw["provider_timestamp_ms"])/1000,timezone.utc).astimezone(BEIJING)
            expected=("sh" if thscode.endswith(".SH") else "sz")+code
            if raw.get("provider_symbol")!=expected or raw.get("tradable") is not True:
                return code,None,"PROVIDER_SYMBOL_OR_TRADABILITY_INVALID"
            row={"symbol":code,"name":raw.get("name"),"provider":"tencent_qq","quality_status":"PASS",
                 "open":raw.get("open_price"),"high":raw.get("high_price"),"low":raw.get("low_price"),
                 "close":raw.get("last_price"),"prev_close":raw.get("prev_price"),
                 "volume":raw.get("volume"),"amount":raw.get("turnover"),"tradable":raw.get("tradable"),
                 "trading_status":raw.get("trading_status"),"provider_symbol":raw.get("provider_symbol"),
                 "provider_timestamp_ms":raw.get("provider_timestamp_ms")}
            if stamp.date().isoformat()!=day or stamp>receipt:
                return code,None,"PROVIDER_TIME_WRONG_DATE_OR_FUTURE"
            if live and _cn_continuous(receipt) and _cn_continuous(stamp) and (receipt-stamp).total_seconds()<=fresh:
                # Do not backfill a quote from before this snapshot's active
                # session (e.g. morning into afternoon), even if <15m.
                if (capture.time()>=time(13))!=(stamp.time()>=time(13)):
                    return code,None,"PROVIDER_SESSION_MISMATCH"
                q=quote_for(row,code,stamp,stamp,receipt,True,None,None,"SCHEDULED_DIRECT_PROVIDER")
            elif close and stamp.time()==time(15):
                q=quote_for(row,code,stamp,stamp,receipt,False,None,None,"SCHEDULED_DIRECT_TERMINAL_PROVIDER")
            elif midday and time(9,30)<=stamp.time()<=time(11,30) and (datetime.combine(stamp.date(),time(11,30),tzinfo=BEIJING)-stamp).total_seconds()<=fresh:
                q=quote_for(row,code,stamp,stamp,receipt,False,None,None,"SCHEDULED_DIRECT_MORNING_PROVIDER")
            else:
                return code,None,"PROVIDER_EFFECTIVE_SESSION_NOT_VERIFIED"
            return code,q,None if q else "PROVIDER_PRICE_FIELDS_INVALID"
        except Exception as exc:
            return code,None,"DIRECT_PROVIDER_FAILED:"+type(exc).__name__
    errors={}
    if allow_refresh and (live or close or midday) and budget:
        attempted=budget
        with ThreadPoolExecutor(max_workers=min(8,budget)) as executor:
            for code,q,error in executor.map(collect,missing[:budget]):
                if q:resolved[code]=q
                else:errors[code]=error
    cutoff=clock()
    # A long-running producer may have reached a session boundary or outrun
    # freshness; no stale earlier result can survive as executable.
    for code,q in list(resolved.items()):
        if q["freshness"]=="FRESH":
            t=_strict_market_time(q["data_time_beijing"])
            if not _cn_continuous(cutoff) or not t or (cutoff-t).total_seconds()>fresh:
                resolved.pop(code);errors[code]="EXECUTABLE_QUOTE_EXPIRED_BEFORE_PUBLICATION"
    result.update(quotes=[resolved[code] for code in codes if code in resolved],
                  refresh_failures=[{"symbol":code,"error":errors.get(code,"AUCTION_NO_VERIFIED_EXECUTABLE_PRICE" if node=="auction" else "NO_VERIFIED_FORMAL_QUOTE")} for code in codes if code not in resolved],
                  direct_provider_attempted=attempted,core_or_archived_count=len([q for q in resolved.values() if q.get("source_snapshot_identity")]),
                  generated_at_beijing=cutoff.isoformat(timespec="seconds"))
    result["candidate_quote_binding"]["quote_publication_cutoff_beijing"]=result["generated_at_beijing"]
    return result
