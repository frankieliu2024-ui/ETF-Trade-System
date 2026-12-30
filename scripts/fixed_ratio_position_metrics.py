from __future__ import annotations

import json
import math
from datetime import datetime, time, timezone, timedelta
from pathlib import Path
from uuid import uuid4

try:
    from state_manager import atomic_json_write
except ModuleNotFoundError:
    from scripts.state_manager import atomic_json_write

SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")
STATE_PATH = "data/state/fixed_ratio_position_metrics.json"


def _number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _price(position):
    return _number(position.get("current_price") or position.get("last_price"))


def _cost(position):
    return _number(position.get("cost") or position.get("cost_price"))


def _return_pct(price, cost):
    if price is None or cost in (None, 0):
        return None
    return (price - cost) / cost * 100.0


def _market_time(value):
    try:
        result = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        return result.astimezone(SHANGHAI) if result.tzinfo else None
    except (TypeError, ValueError):
        return None


def risk_quote_evidence(row: dict | None, snapshot: dict, *, observed_at=None, fresh_max_age_seconds=900) -> dict:
    """Admit a price to fixed-ratio risk, not merely to display.

    Provider observation time is distinct from effective market time. Historical
    snapshots are checked at their own captured time, not at replay wall-clock.
    """
    row = row or {}
    def rejected(reason):
        return {"eligible": False, "effective_as_of": "", "reason": reason}

    if not row:
        return rejected("NO_CANONICAL_QUOTE")
    if str(row.get("quality_status") or "").upper() != "PASS":
        return rejected("QUOTE_QUALITY_NOT_PASS")
    if str(row.get("trading_status") or "").upper() in {"SUSPENDED", "HALTED"}:
        return rejected("SUSPENDED_OR_HALTED")
    if row.get("proxy") or row.get("is_proxy") or "proxy" in str(row.get("provider") or "").lower():
        return rejected("NOT_DIRECT_QUOTE")
    price = _number(row.get("close"))
    if price is None or price <= 0:
        return rejected("QUOTE_PRICE_MISSING")
    provider = _market_time(row.get("as_of_beijing"))
    observed = _market_time(row.get("provider_observed_at_beijing") or observed_at or row.get("captured_at_beijing") or row.get("captured_at") or snapshot.get("captured_at_beijing") or snapshot.get("captured_at"))
    captured = _market_time(snapshot.get("captured_at_beijing") or snapshot.get("captured_at"))
    date = str(snapshot.get("market_date") or "")
    if not provider or not observed or provider > observed or provider.date().isoformat() != date:
        return rejected("PROVIDER_TIME_UNVERIFIED_OR_FUTURE")
    # A stock projection can have its own later observation time; for a normal
    # snapshot row its observation must not extend beyond the enclosing batch.
    if not observed_at and captured and (provider > captured or observed > captured):
        return rejected("PROVIDER_TIME_AFTER_BATCH")
    if row.get("provider_timestamp_ms") not in (None, "", 0):
        try:
            stamp = datetime.fromtimestamp(float(row["provider_timestamp_ms"]) / 1000, tz=SHANGHAI)
            if stamp.replace(microsecond=0) != provider.replace(microsecond=0):
                return rejected("PROVIDER_TIMESTAMP_MISMATCH")
        except (TypeError, ValueError, OverflowError, OSError):
            return rejected("PROVIDER_TIMESTAMP_UNVERIFIED")
    if str(row.get("freshness_status") or "").upper() in {"UNKNOWN", "STALE", "DEGRADED", "MISSING", "PREVIOUS_SESSION_REFERENCE"}:
        return rejected("QUOTE_TIME_NOT_QUALIFIED")
    phase = str(row.get("market_phase") or snapshot.get("market_phase") or "").upper()
    node = str(snapshot.get("node") or "").lower()
    # Same-day verified closing snapshot: economic time is 15:00 even when the
    # provider reports a later observation, as specified by the close contract.
    effective = _market_time(snapshot.get("effective_market_time_beijing"))
    if node in {"close", "1500"} and snapshot.get("planned_time") == "15:00":
        if (
            effective and effective.date().isoformat() == date and effective.time() == time(15, 0)
            and effective <= provider <= observed
            and str(snapshot.get("quality_status") or "").upper() in {"PASS", "DEGRADED"}
            and all(row.get(field) is not None for field in ("open", "high", "low", "close", "volume", "amount"))
            and row.get("tradable") is not False
        ):
            return {"eligible": True, "effective_as_of": effective.isoformat(), "reason": "VERIFIED_SESSION_CLOSE"}
        return rejected("CLOSE_EFFECTIVE_TIME_UNVERIFIED")
    # Noon observations issued after 11:30 do not by themselves establish when
    # the quoted price traded. The producer may establish a real morning time,
    # or older canonical rows may themselves carry the actual morning timestamp.
    if phase == "MIDDAY_BREAK" or str(snapshot.get("market_phase") or "").upper() == "MIDDAY_BREAK":
        morning_time = _market_time(row.get("effective_market_time_beijing")) or provider
        if (
            morning_time.date().isoformat() == date
            and time(9, 30) <= morning_time.time() <= time(11, 30)
            and morning_time <= provider <= observed
            and (provider == morning_time or str(row.get("freshness_status") or "").upper() == "SESSION_REFERENCE")
        ):
            return {"eligible": True, "effective_as_of": morning_time.isoformat(), "reason": "VERIFIED_MORNING_REFERENCE"}
        return rejected("MIDDAY_EFFECTIVE_TIME_UNVERIFIED")
    if row.get("tradable") is False:
        return rejected("NON_TRADABLE_QUOTE")
    if (
        (phase == "CONTINUOUS_MORNING" and time(9, 30) <= provider.time() <= time(11, 30))
        or (phase == "CONTINUOUS_AFTERNOON" and time(13, 0) <= provider.time() < time(14, 57))
    ):
        if (observed - provider).total_seconds() > fresh_max_age_seconds or (
            str(row.get("freshness_status") or "").upper() != "FRESH"
            and not (observed_at and not row.get("freshness_status"))
        ):
            return rejected("CONTINUOUS_QUOTE_NOT_FRESH")
        return {"eligible": True, "effective_as_of": provider.isoformat(), "reason": "VERIFIED_CONTINUOUS_QUOTE"}
    return rejected("NO_VERIFIED_TRADED_PRICE")


def position_risk_quote(position: dict, record: dict | None = None) -> dict:
    quote = position.get("fixed_ratio_quote")
    if isinstance(quote, dict):
        effective = _market_time(quote.get("effective_as_of"))
        if quote.get("eligible") is True and effective is None:
            return {"eligible": False, "effective_as_of": "", "reason": "QUOTE_EFFECTIVE_TIME_MISSING"}
        covered = _market_time((record or {}).get("coverage_as_of"))
        if effective and covered and effective < covered:
            return {"eligible": False, "effective_as_of": "", "reason": "QUOTE_OLDER_THAN_ACCEPTED_COVERAGE"}
        return quote
    return {
        "eligible": False, "effective_as_of": "", "reason": "NO_CANONICAL_QUOTE"
    }


def _load(root: Path) -> dict:
    path = root / STATE_PATH
    if not path.exists():
        return {"schema_version": 1, "positions": {}}
    # Never replace a malformed/conflicted existing lifecycle file with a new
    # empty set. That silently resets every peak on the next account projection.
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not isinstance(value.get("positions"), dict):
        raise ValueError("invalid existing fixed-ratio lifecycle state")
    return value


def refresh_fixed_ratio_metrics(root: Path, account: dict) -> dict:
    """Maintain one monotonic high-water record per confirmed holding lifecycle.

    A new BUY fact, a re-entry after zero quantity, or a quantity increase starts
    a new baseline. Otherwise the high-water return cannot decrease.
    """
    state = _load(root)
    records = state.setdefault("positions", {})
    now = str(account.get("updated_at") or datetime.now(SHANGHAI).isoformat(timespec="seconds"))
    trades_by_id = {str(t.get("event_id") or ""): t for t in (account.get("trades") or []) if isinstance(t, dict) and t.get("event_id")}
    trades_by_id.update({str(t["event_id"]): t for t in (account.get("confirmed_trades") or []) if isinstance(t, dict) and t.get("event_id")})
    trades = list(trades_by_id.values())
    for position in account.get("positions") or []:
        code = str(position.get("code") or "").strip()
        if not code:
            continue
        quantity = int(position.get("quantity") or 0)
        cost = _cost(position)
        price = _price(position)
        quote = position_risk_quote(position)
        effective = _market_time(quote.get("effective_as_of"))
        risk_price = price if quote.get("eligible") is True and effective is not None else None
        coverage_as_of = effective.isoformat() if risk_price is not None else ""
        coverage_quality = str(position.get("_market_snapshot_quality") or position.get("market_quality_status") or "")

        record = records.get(code) if isinstance(records.get(code), dict) else {}
        seen_trade_ids = set(record.get("seen_trade_event_ids") or [])
        new_buy = False
        latest_buy_at = None
        for trade in trades:
            if str(trade.get("code") or "").strip() != code:
                continue
            event_id = str(trade.get("event_id") or "").strip()
            if str(trade.get("side") or "").upper() == "BUY" and event_id:
                buy_at = _market_time(trade.get("executed_at_beijing"))
                if buy_at and (latest_buy_at is None or buy_at > latest_buy_at):
                    latest_buy_at = buy_at
                baseline_at = _market_time(record.get("baseline_at"))
                # A newly observed *old* event ID is not a new economic buy.
                # The canonical quantity increase remains an independent reset.
                if event_id not in seen_trade_ids and (
                    not record or (buy_at is not None and baseline_at is not None and buy_at > baseline_at)
                ):
                    new_buy = True
            if event_id:
                seen_trade_ids.add(event_id)
        reset = (
            not record
            or str(record.get("lifecycle_status") or "").upper() == "CLOSED"
            or new_buy
            or quantity > int(record.get("last_quantity") or 0)
        )
        if quantity <= 0:
            record.update({
                "code": code,
                "lifecycle_status": "CLOSED",
                "last_quantity": 0,
                "updated_at": now,
                "seen_trade_event_ids": sorted(seen_trade_ids),
            })
            records[code] = record
            continue
        if reset:
            baseline_cost = cost
            # On a confirmed new buy the preceding market price cannot seed the
            # new protection cycle. Account observation time alone is not a fill.
            if latest_buy_at is not None and effective is not None and effective < latest_buy_at:
                risk_price = None
                coverage_as_of = ""
            current_return = _return_pct(risk_price, baseline_cost)
            high_water = max(0.0, current_return) if current_return is not None else 0.0
            record = {
                "code": code,
                "lifecycle_id": f"{code}-{now}-{uuid4().hex[:8]}",
                "lifecycle_status": "ACTIVE",
                "baseline_cost": baseline_cost,
                "baseline_at": now,
                "high_water_return_pct": high_water,
                "high_water_at": coverage_as_of,
                "peak_price": risk_price if current_return is not None else None,
                "peak_price_basis": "OBSERVED_SINCE_RESET",
                "last_quantity": quantity,
                "updated_at": now,
                "coverage_status": "风险行情已覆盖" if current_return is not None else "风险行情未覆盖",
                "coverage_as_of": coverage_as_of if current_return is not None else "",
                "coverage_quality": coverage_quality if current_return is not None else "",
                "seen_trade_event_ids": sorted(seen_trade_ids),
            }
        else:
            baseline_cost = _number(record.get("baseline_cost")) or cost
            old_high = _number(record.get("high_water_return_pct"))
            previous_coverage = _market_time(record.get("coverage_as_of"))
            if previous_coverage is not None and effective is not None and effective < previous_coverage:
                risk_price = None
            peak_price = _number(record.get("peak_price"))
            peak_basis = str(record.get("peak_price_basis") or "LEGACY_ZERO_FLOOR_UNKNOWN")
            if peak_price is None and old_high is not None and old_high > 0 and baseline_cost and record.get("high_water_at"):
                # A positive stored return was an observed price above cost,
                # unlike the artificial zero floor at protection initialization.
                peak_price = baseline_cost * (1 + old_high / 100)
                peak_basis = "INFERRED_FROM_RECORDED_POSITIVE_PEAK"
            if cost is not None and cost > 0 and baseline_cost is not None and abs(cost - baseline_cost) > 1e-9:
                if peak_price is not None:
                    baseline_cost = cost
                    old_high = max(0.0, _return_pct(peak_price, cost))
                    record["cost_revaluation_status"] = "REVALUED_EXISTING_PEAK_PRICE"
                elif cost >= baseline_cost or (risk_price is not None and risk_price >= baseline_cost):
                    # A zero peak is only an upper bound on past prices. A
                    # higher cost or a new quote above that bound is sufficient
                    # to prove the peak under the new cost without inventing it.
                    baseline_cost = cost
                    old_high = 0.0
                    record["cost_revaluation_status"] = "REVALUED_ZERO_BOUND"
                else:
                    risk_price = None
                    record["cost_revaluation_status"] = "PEAK_PRICE_UNCONFIRMED_AFTER_COST_CHANGE"
            current_return = _return_pct(risk_price, baseline_cost)
            high_water = max(old_high if old_high is not None else 0.0,
                             current_return if current_return is not None else 0.0)
            if current_return is not None:
                if high_water != old_high or not record.get("high_water_at"):
                    record["high_water_at"] = coverage_as_of
                if peak_price is not None and risk_price > peak_price:
                    peak_price = risk_price
                    peak_basis = "OBSERVED_PEAK"
                elif peak_price is None and (
                    peak_basis == "OBSERVED_SINCE_RESET" or (baseline_cost and risk_price >= baseline_cost)
                ):
                    peak_price = risk_price
                    peak_basis = "OBSERVED_PEAK"
                record.update({
                    "coverage_status": "风险行情已覆盖",
                    "coverage_as_of": coverage_as_of,
                    "coverage_quality": coverage_quality,
                })
            record["peak_price"] = peak_price
            record["peak_price_basis"] = peak_basis
            record.update({
                "lifecycle_status": "ACTIVE",
                "baseline_cost": baseline_cost,
                "high_water_return_pct": high_water,
                "last_quantity": quantity,
                "updated_at": now,
                "seen_trade_event_ids": sorted(seen_trade_ids),
            })
        records[code] = record
    state["schema_version"] = 2
    state["updated_at"] = now
    atomic_json_write(root / STATE_PATH, state)
    return records
