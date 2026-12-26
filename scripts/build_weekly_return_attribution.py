"""Build an evidence-bounded weekly return attribution bridge.

This is a reconciliation projection, not a new accounting owner. It records the
known account/trade/cash components and leaves realized-vs-unrealized and exact
price attribution open until complete broker and date-aligned holdings data exist.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(os.environ.get("ETF_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def is_last_legal_day_of_week(market_date: str, closed_dates: set[str]) -> bool:
    try:
        day = date.fromisoformat(market_date)
    except ValueError:
        return False
    for offset in range(1, 7 - day.weekday()):
        candidate = day + timedelta(days=offset)
        if candidate.weekday() < 5 and candidate.isoformat() not in closed_dates:
            return False
    return True


def f(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None




def _account_positions(account: dict) -> dict:
    positions = account.get("positions") if isinstance(account, dict) else []
    result = {}
    for row in positions or []:
        if not isinstance(row, dict):
            continue
        code = str(row.get("code") or row.get("security_code") or row.get("symbol") or "").strip()
        asset_class = str(row.get("asset_class") or row.get("asset_type") or row.get("security_type") or row.get("position_type") or "").upper()
        if not code or asset_class in {"OTHER", "CONVERTIBLE_BOND", "BOND", "CASH", "MONEY", "CASH_EQUIVALENT"}:
            continue
        qty = f(row.get("quantity") or row.get("qty") or row.get("shares"))
        value = f(row.get("market_value") or row.get("value") or row.get("marketValue"))
        price = value / qty if qty not in (None, 0) and value is not None else f(row.get("last_price") or row.get("current_price") or row.get("price"))
        if value is None and qty is not None and price is not None:
            value = round(qty * price, 2)
        result[code] = {
            "code": code,
            "name": row.get("name") or row.get("security_name") or "",
            "quantity": qty,
            "market_value": value,
            "price": price,
            "asset_class": asset_class,
        }
    return result


def _non_security_value(account: dict) -> float:
    positions = account.get("positions") if isinstance(account, dict) else []
    security_classes = {"ETF", "EQUITY", "STOCK", "FUND", "SECURITY"}
    total = 0.0
    for row in positions or []:
        if not isinstance(row, dict):
            continue
        asset_class = str(row.get("asset_class") or row.get("asset_type") or row.get("security_type") or row.get("position_type") or "").upper()
        if asset_class in security_classes:
            continue
        value = f(row.get("market_value") or row.get("value") or row.get("marketValue"))
        if value is not None:
            total += value
    return round(total, 2)


def _dated_close_account(root: Path, date_text: str) -> tuple[dict, str]:
    """Use one exact, complete broker close; never a prior date or trade-only ingress."""
    candidates = []
    for path in (root / "requests/account_sync").glob("*.json"):
        req = load_json(path, {})
        if (req.get("request_type") != "ACCOUNT_FACT_REFRESH"
            or req.get("formal_fact_type") != "BROKER_SCREENSHOT_ACCOUNT_FACT"
            or req.get("source") != "CHATGPT_USER_BROKER_SCREENSHOT"
            or req.get("market_date") != date_text):
            continue
        fact = req.get("account_fact")
        if not isinstance(fact, dict):
            continue
        if (fact.get("last_confirmed_market_date") != date_text
            or fact.get("status") != "VALID"
            or fact.get("positions_completeness", "COMPLETE") != "COMPLETE"
            or not isinstance(fact.get("positions"), list)
            or f(fact.get("total_asset")) is None):
            continue
        observed = str(req.get("screenshot_captured_at_beijing") or fact.get("account_screenshot_captured_at_beijing") or "")
        if observed[:10] != date_text or not (f"{date_text}T15:00:00" <= observed[:19] <= f"{date_text}T23:59:59"):
            continue
        candidates.append((observed, path, fact))
    if not candidates:
        return {}, ""
    newest = max(x[0] for x in candidates)
    same_time = [(path, fact) for observed, path, fact in candidates if observed == newest]
    if any(fact != same_time[0][1] for _, fact in same_time):
        return {}, ""
    path, fact = min(same_time, key=lambda x: x[0])
    return fact, str(path.relative_to(root))


def _weekly_days(current_date: str, calendar: dict) -> tuple[list[date], date | None]:
    try:
        end = date.fromisoformat(current_date)
        first = date.fromisoformat(calendar["coverage_start"])
        last = date.fromisoformat(calendar["coverage_end"])
    except (KeyError, TypeError, ValueError):
        return [], None
    start = end - timedelta(days=end.weekday())
    # Both the entire closing week and its preceding week must be covered.
    if first > start - timedelta(days=7) or last < start + timedelta(days=4):
        return [], None
    closed = set(calendar.get("closed_dates") or [])
    days = [start + timedelta(days=i) for i in range(5) if (start + timedelta(days=i)).isoformat() not in closed]
    if not days or days[-1] != end:
        return [], None
    cursor = start - timedelta(days=1)
    for _ in range(30):
        if cursor < first:
            break
        if cursor.weekday() < 5 and cursor.isoformat() not in closed:
            return days, cursor
        cursor -= timedelta(days=1)
    return days, None


def _strict_decomposition(
    prior_account: dict,
    current_account: dict,
    trade_rows: list,
    statement_complete: bool,
    observed_change: float | None,
    confirmed_fees: float,
) -> dict:
    result = {
        "status": "NOT_COMPLETE",
        "method": "FAIL_CLOSED",
        "price_change_effect": None,
        "realized_pnl": None,
        "unrealized_pnl": None,
        "fee_effect": round(-confirmed_fees, 2),
        "other_asset_effect": None,
        "residual": None,
        "reason": "",
        "security_components": [],
    }
    if not statement_complete:
        result["reason"] = "COMPLETE_EXECUTED_TRANSACTION_SCOPE_REQUIRED"
        return result
    if observed_change is None or not prior_account or not current_account:
        result["reason"] = "DATE_ALIGNED_ACCOUNT_ENDPOINTS_REQUIRED"
        return result

    start_positions = _account_positions(prior_account)
    end_positions = _account_positions(current_account)
    if not start_positions or not end_positions:
        result["reason"] = "ACCOUNT_POSITIONS_REQUIRED"
        return result

    buys = {}
    sells = {}
    for trade in trade_rows:
        code = str(trade.get("code") or "").strip()
        quantity = f(trade.get("quantity"))
        price = f(trade.get("price"))
        side = str(trade.get("side") or "").upper()
        if not code or quantity is None or quantity <= 0 or price is None:
            result["reason"] = "TRADE_QUANTITY_AND_PRICE_REQUIRED"
            return result
        bucket = buys if side in {"BUY", "B"} else sells if side in {"SELL", "S"} else None
        if bucket is None:
            result["reason"] = "SUPPORTED_TRADE_SIDE_REQUIRED"
            return result
        bucket.setdefault(code, []).append({"quantity": quantity, "price": price, "name": trade.get("name") or ""})

    all_codes = set(start_positions) | set(end_positions) | set(buys) | set(sells)
    for code in sorted(all_codes):
        start_qty = f(start_positions.get(code, {}).get("quantity")) or 0.0
        end_qty = f(end_positions.get(code, {}).get("quantity")) or 0.0
        bought_qty = sum(item["quantity"] for item in buys.get(code, []))
        sold_qty = sum(item["quantity"] for item in sells.get(code, []))
        if abs(end_qty - (start_qty + bought_qty - sold_qty)) > 0.01:
            result["reason"] = "POSITION_QUANTITY_BRIDGE_FAILED"
            return result
    if sells:
        result["reason"] = "SELL_COST_BASIS_REQUIRED"
        return result

    price_effect = 0.0
    components = []
    for code in sorted(all_codes):
        start = start_positions.get(code)
        end = end_positions.get(code)
        if start and f(start.get("quantity")) and end and f(end.get("quantity")):
            start_price = f(start.get("price"))
            end_price = f(end.get("price"))
            if start_price is None or end_price is None:
                result["reason"] = "ENDPOINT_MARKS_REQUIRED"
                return result
            qty = f(start.get("quantity"))
            effect = (end_price - start_price) * qty
            price_effect += effect
            components.append({
                "code": code,
                "name": end.get("name") or start.get("name") or "",
                "quantity": qty,
                "start_price": round(start_price, 6),
                "end_price": round(end_price, 6),
                "effect": round(effect, 2),
                "classification": "UNREALIZED_PNL",
            })
        for item in buys.get(code, []):
            if not end or not f(end.get("quantity")) or f(end.get("price")) is None:
                result["reason"] = "BOUGHT_LOT_ENDPOINT_MARK_REQUIRED"
                return result
            effect = (f(end.get("price")) - item["price"]) * item["quantity"]
            price_effect += effect
            components.append({
                "code": code,
                "name": end.get("name") or item.get("name") or "",
                "quantity": item["quantity"],
                "purchase_price": round(item["price"], 6),
                "end_price": round(f(end.get("price")), 6),
                "effect": round(effect, 2),
                "classification": "UNREALIZED_PNL",
            })

    other_effect = round(_non_security_value(current_account) - _non_security_value(prior_account), 2)
    fee_effect = round(-confirmed_fees, 2)
    residual = round(observed_change - price_effect - fee_effect - other_effect, 2)
    result.update({
        "method": "DATE_ALIGNED_ENDPOINT_MARK_TO_MARKET_PLUS_EXECUTED_BUY_LOTS_PLUS_FEES",
        "price_change_effect": round(price_effect, 2),
        "realized_pnl": 0.0,
        "unrealized_pnl": round(price_effect, 2),
        "other_asset_effect": other_effect,
        "fee_effect": fee_effect,
        "residual": residual,
        "security_components": components,
    })
    if abs(residual) <= 0.01:
        result["status"] = "COMPLETE"
        result["reason"] = "STRICT_BRIDGE_CLOSED"
    else:
        result["reason"] = "STRICT_BRIDGE_RESIDUAL_NONZERO"
    return result


def _number(value) -> Decimal | None:
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _cny(n: Decimal | None) -> float | None:
    return float(n.quantize(Decimal("0.01"))) if n is not None else None


def _broker_time(value) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t.astimezone(timezone(timedelta(hours=8))) if t.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def _week_fifo_split(open_qty, open_value, close_value, trades):
    """Period P&L uses opening market value, never the broker's lifetime cost."""
    lots = [[open_qty, open_value / open_qty]] if open_qty else []
    realized = Decimal(0)
    if any(t["side"] == "SELL" for t in trades):
        for day in {t["execution_date"] for t in trades}:
            same_day = [t for t in trades if t["execution_date"] == day]
            if len(same_day) > 1 and any(t["side"] == "BUY" for t in same_day):
                times = [_broker_time(t["executed_at_beijing"]) for t in same_day]
                if None in times or len(set(times)) != len(times):
                    return None, None
    ordered = sorted(trades, key=lambda t: (
        t["execution_date"],
        (_broker_time(t["executed_at_beijing"]).isoformat() if _broker_time(t["executed_at_beijing"]) else ""),
    ))
    for row in ordered:
        qty, unit = row["qty_decimal"], row["gross_decimal"] / row["qty_decimal"]
        if row["side"] == "BUY":
            lots.append([qty, unit])
            continue
        remaining_cost = Decimal(0)
        while qty > 0 and lots:
            take = min(qty, lots[0][0])
            qty -= take
            lots[0][0] -= take
            remaining_cost += take * lots[0][1]
            if not lots[0][0]:
                lots.pop(0)
        if qty:
            return None, None
        realized += row["gross_decimal"] - remaining_cost
    unrealized = close_value - sum(qty * cost for qty, cost in lots)
    return realized, unrealized


def _weekly_etf_price_bridge(start_account: dict, end_account: dict, trades: list[dict], quantity_bridge: str) -> dict:
    out = {"status": "UNAVAILABLE", "gross_price_pnl": None, "realized_vs_opening_mark": None,
           "unrealized_vs_period_basis": None, "net_etf_pnl": None, "nontrade_cash_flow": None,
           "basis": "BROKER_CLOSING_MARKS_AND_MATCHED_EXECUTED_TRADES_EXCLUDES_FEES_AND_NONTRADE_CASH"}
    if quantity_bridge != "MATCHED":
        return {**out, "reason": "EXACT_ENDPOINT_QUANTITY_BRIDGE_REQUIRED"}
    classes = {}
    endpoints = []
    for account in (start_account, end_account):
        keyed = {}
        for row in account.get("positions") or []:
            code = str(row.get("code") or "")
            role = str(row.get("asset_type") or row.get("asset_class") or "").upper()
            if not code or not role or code in keyed or (code in classes and classes[code] != role):
                return {**out, "reason": "UNAMBIGUOUS_ENDPOINT_SECURITY_SCOPE_REQUIRED"}
            classes[code] = role
            if role == "ETF":
                qty, value = _number(row.get("quantity")), _number(row.get("market_value"))
                if qty is None or qty <= 0 or value is None or value <= 0:
                    return {**out, "reason": "COMPLETE_BROKER_ETF_MARKS_REQUIRED"}
                keyed[code] = (qty, value)
            else:
                keyed[code] = None
        endpoints.append({k: v for k, v in keyed.items() if v is not None})
    etf_trades = {}
    for row in trades:
        code = row["code"]
        declared_role = str(row["asset_type"] or "").upper()
        role = classes.get(code) or declared_role
        if not role or (declared_role and declared_role != role):
            return {**out, "reason": "UNAMBIGUOUS_TRADE_SECURITY_SCOPE_REQUIRED"}
        if role != "ETF":
            continue
        qty, price = _number(row["quantity"]), _number(row["price"])
        if qty is None or qty <= 0 or price is None or price <= 0:
            return {**out, "reason": "VERIFIED_ETF_EXECUTION_PRICE_AND_QUANTITY_REQUIRED"}
        gross = qty * price
        reported = _number(row["reported_amount"])
        if reported is not None and abs(gross - reported) > Decimal("0.01"):
            return {**out, "reason": "ETF_EXECUTION_AMOUNT_CONFLICT"}
        etf_trades.setdefault(code, []).append({**row, "qty_decimal": qty, "gross_decimal": gross})
    opening, ending = endpoints
    zero = Decimal(0)
    before, after, buys, sells, realized, unrealized, split = (zero,) * 6 + (True,)
    for code in sorted(opening.keys() | ending.keys() | etf_trades.keys()):
        open_qty, open_value = opening.get(code, (zero, zero))
        end_qty, end_value = ending.get(code, (zero, zero))
        rows = etf_trades.get(code, [])
        buy_qty = sum(t["qty_decimal"] for t in rows if t["side"] == "BUY")
        sell_qty = sum(t["qty_decimal"] for t in rows if t["side"] == "SELL")
        if open_qty + buy_qty - sell_qty != end_qty:
            return {**out, "reason": "ETF_ONLY_POSITION_QUANTITY_MISMATCH"}
        before += open_value
        after += end_value
        buys += sum(t["gross_decimal"] for t in rows if t["side"] == "BUY")
        sells += sum(t["gross_decimal"] for t in rows if t["side"] == "SELL")
        rp, up = _week_fifo_split(open_qty, open_value, end_value, rows)
        if rp is None or up is None:
            split = False
        else:
            realized += rp
            unrealized += up
    trade_list = [row for rows in etf_trades.values() for row in rows]
    fees = [_number(row["fee_amount"]) for row in trade_list]
    unknown_fees = sum(fee is None for fee in fees)
    gross = after - before + sells - buys
    if split and abs(gross - realized - unrealized) > Decimal("0.0001"):
        split = False
    return {**out, "status": "EVIDENCED_GROSS_PRICE_PNL",
            "opening_broker_etf_value": _cny(before), "ending_broker_etf_value": _cny(after),
            "gross_buy_executions": _cny(buys), "gross_sell_executions": _cny(sells),
            "gross_price_pnl": _cny(gross),
            "realized_vs_opening_mark": _cny(realized) if split else None,
            "unrealized_vs_period_basis": _cny(unrealized) if split else None,
            "etf_trade_count": len(trade_list),
            "unknown_etf_fee_count": unknown_fees,
            "all_trade_fees_confirmed": bool(trade_list) and not unknown_fees,
            "gross_price_pnl_after_confirmed_trade_fees": _cny(gross - sum(fees, zero)) if trade_list and not unknown_fees else None,
            "reason": "BROKER_MARK_AND_EXECUTION_BRIDGE_CLOSED; NET_CASH_AND_FEES_SEPARATE"}


def project(root: Path, current: dict, close_contract: dict) -> dict:
    """Read-only period evidence for the existing review, not another producer."""
    date_text = str(current.get("market_date") or "")
    base = {"schema_version": "1.0", "layer": "WEEKLY_RETURN_ATTRIBUTION",
            "read_only": True, "market_date": date_text, "status": "NOT_AVAILABLE",
            "strict_decomposition_status": "NOT_COMPLETE"}
    if not close_contract.get("verified_session_close") or close_contract.get("market_date") != date_text:
        return {**base, "reason": "VERIFIED_WEEK_END_CLOSE_REQUIRED"}
    calendar = load_json(root / "config/market/a_share_trading_calendar_2026.json", {})
    days, prior = _weekly_days(date_text, calendar)
    if not days or prior is None:
        return {**base, "reason": "VERIFIED_LAST_LEGAL_DAY_AND_PRIOR_SESSION_REQUIRED"}
    start_account, start_path = _dated_close_account(root, prior.isoformat())
    end_account, end_path = _dated_close_account(root, date_text)
    trade_rows = []
    seen = set()
    allowed_dates = {x.isoformat() for x in days}
    for path in sorted((root / "events/trades").glob("*.json")):
        trade = load_json(path, {})
        event_id = str(trade.get("event_id") or "")
        execution_date = str(trade.get("executed_at_beijing") or trade.get("executed_at") or trade.get("execution_date") or "")[:10]
        if (not event_id or event_id in seen or execution_date not in allowed_dates
            or str(trade.get("execution_status") or "").upper() != "EXECUTED"
            or str(trade.get("replay_semantics") or "").upper() == "FACT_ENRICHMENT_ONLY"):
            continue
        seen.add(event_id)
        raw_fee = trade.get("fee_amount") if trade.get("fee_amount") is not None else trade.get("fee")
        raw_flow = trade.get("cash_flow_amount") if trade.get("cash_flow_amount") is not None else trade.get("net_cash_effect")
        trade_rows.append({
            "trade_event_id": event_id,
            "execution_date": execution_date,
            "executed_at_beijing": trade.get("executed_at_beijing") or trade.get("executed_at"),
            "asset_type": trade.get("asset_type"),
            "reported_amount": trade.get("amount") if trade.get("amount") is not None else trade.get("gross_amount"),
            "code": str(trade.get("code") or ""),
            "side": str(trade.get("side") or "").upper(),
            "quantity": f(trade.get("quantity")),
            "price": f(trade.get("price")),
            "fee_amount": f(raw_fee) if str(trade.get("fee_status") or "").upper() == "CONFIRMED" else None,
            "cash_flow_amount": f(raw_flow),
        })
    starting_asset = f(start_account.get("total_asset"))
    ending_asset = f(end_account.get("total_asset"))
    observed = round(ending_asset - starting_asset, 2) if starting_asset is not None and ending_asset is not None else None
    fee_values = [x["fee_amount"] for x in trade_rows if x["fee_amount"] is not None]
    cash_values = [x["cash_flow_amount"] for x in trade_rows if x["cash_flow_amount"] is not None]
    fee_unknown = len(trade_rows) - len(fee_values)
    cash_unknown = len(trade_rows) - len(cash_values)
    signed = {}
    malformed = False
    for row in trade_rows:
        if not row["code"] or row["quantity"] is None or row["quantity"] <= 0 or row["side"] not in {"BUY", "SELL"}:
            malformed = True
            continue
        code = row["code"]
        signed[code] = signed.get(code, 0) + row["quantity"] * (1 if row["side"] == "BUY" else -1)
    start_positions, end_positions = _account_positions(start_account), _account_positions(end_account)
    mismatches = []
    for code in sorted(start_positions.keys() | end_positions.keys() | signed.keys()):
        before, after = start_positions.get(code, {}).get("quantity", 0), end_positions.get(code, {}).get("quantity", 0)
        if before is None or after is None or abs(before + signed.get(code, 0) - after) > 0.01:
            mismatches.append(code)
    bridge = "MATCHED" if start_path and end_path and not malformed and not mismatches else "UNCONFIRMED"
    return {
        **base,
        "status": "PARTIAL" if observed is not None else "NOT_AVAILABLE",
        "week_start": days[0].isoformat(),
        "week_end": date_text,
        "opening_close_market_date": prior.isoformat(),
        "opening_account_source": start_path,
        "ending_account_source": end_path,
        "close_snapshot": close_contract.get("latest_snapshot"),
        "starting_total_asset": starting_asset,
        "ending_total_asset": ending_asset,
        "observed_total_asset_change": observed,
        "position_quantity_bridge": {"status": bridge, "mismatched_codes": mismatches},
        "confirmed_trade_count": len(trade_rows),
        "confirmed_trades": trade_rows,
        "confirmed_trade_fees": round(sum(fee_values), 2) if fee_values else None,
        "unknown_fee_count": fee_unknown,
        "confirmed_trade_cash_flow": round(sum(cash_values), 2) if cash_values else None,
        "unknown_trade_cash_flow_count": cash_unknown,
        "etf_weekly_price_attribution": _weekly_etf_price_bridge(start_account, end_account, trade_rows, bridge),
        "strict_decomposition": {
            "status": "NOT_COMPLETE",
            "reason": "EVIDENCE_SCOPED_NET_RETURN_NOT_ESTABLISHED",
            "realized_pnl": None,
            "unrealized_pnl": None,
        },
        "boundary": "账户端点差异不等于ETF收益。持仓数量勾稽不证明现金流完整或无往返成交。归因未独立勾稽的卖出成本、账户现金流及费用不得写零或估算。",
    }


def build() -> dict:
    try:
        from build_post_market_review import build_close_data_contract
    except ModuleNotFoundError:
        from scripts.build_post_market_review import build_close_data_contract
    current = load_json(ROOT / "data/state/CURRENT.json", {})
    # The legacy CLI is now read-only, just like the two consumers.
    return project(ROOT, current, build_close_data_contract(ROOT, current))


if __name__ == "__main__":
    print(json.dumps(build(), ensure_ascii=False))
