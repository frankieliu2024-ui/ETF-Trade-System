"""Canonical refresh of the current Opportunity projection from the latest Discovery.

A new verified Discovery invalidates the prior pending opportunity input. This
refresh never promotes a candidate, grants Trial/Confirm, or creates a trade.
The formal decision/state-sync producer may later replace this pending projection
with a DECIDED projection using the same source Discovery.
"""
from __future__ import annotations

import json
import os
from decimal import Decimal, InvalidOperation
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path

try:
    from state_manager import atomic_json_write
except ModuleNotFoundError:
    from scripts.state_manager import atomic_json_write

ROOT = Path(os.environ.get("ETF_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()
SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")

def _load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default

# Mirror only the execution arithmetic of MASTER §5.1/5.2/5.4/7.2.
# These are caps, not recommended amounts, trade permissions, or actual orders.
_BUY_UNIT = 100
_AMOUNT_CAPS = (5000, 10000, 20000, 30000)


def _decimal(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _etf_code(value):
    code = str(value or "").strip().upper().split(".")[0]
    return code if re.fullmatch(r"[15]\d{5}", code) else ""


def _buy_unit_arithmetic(price, deployable_cash):
    """Reference-only rounding at a pinned price; no synthetic executable quote.

    Cash is the as-of canonical deployable value, never ledger cash. It is an
    input to capital competition only: potential releases are not counted here.
    The caller must recheck legal funding, fees, price and lots before action.
    """
    price = _decimal(price)
    cash = _decimal(deployable_cash)
    if price is None or price <= 0:
        return {"reference_price_yuan": None, "minimum_unit_principal_yuan": None,
                "tiers": {}, "status": "PRICE_UNCONFIRMED"}
    lot_principal = price * _BUY_UNIT
    tiers = {}
    for cap in _AMOUNT_CAPS:
        try:
            shares = int(Decimal(cap) // lot_principal) * _BUY_UNIT
        except (InvalidOperation, OverflowError):
            return {"reference_price_yuan": None, "minimum_unit_principal_yuan": None,
                    "tiers": {}, "status": "PRICE_UNCONFIRMED"}
        principal = shares * price
        tiers[str(cap)] = {
            "max_shares_within_cap_at_reference_price": shares,
            "rounded_principal_yuan": float(principal),
            "lot_fits_cap": shares >= _BUY_UNIT,
            "rounded_principal_fits_deployable_cash_before_fees": (
                principal <= cash if shares and cash is not None else None
            ),
        }
    return {
        "reference_price_yuan": float(price),
        "minimum_unit_principal_yuan": float(lot_principal),
        "tiers": tiers,
        "status": "REFERENCE_ARITHMETIC_ONLY",
    }


def build_buy_amount_precheck(snapshot: dict, discovery: dict, account: dict) -> dict:
    """Expose same-node price/lot/cash constraints for all ETF buy evaluations.

    This leaves Discovery membership and investment qualification unchanged.
    The snapshot owner already verified node identity; the Discovery spot is
    available for pool-external objects where the fixed snapshot has no row.
    A reference price may rule out an amount at that price but never grants
    executable price status. No newer or stale unrelated source is substituted.
    """
    cash = _decimal(account.get("deployable_cash"))
    candidates = {}
    for item in (discovery.get("candidates") or []) + (discovery.get("holding_reviews") or []):
        if isinstance(item, dict):
            code = _etf_code(item.get("code"))
            if code:
                candidates[code] = item
    rows = {
        code: row
        for row in snapshot.get("rows") or []
        if isinstance(row, dict)
        and str(row.get("asset_class") or "").upper() == "ETF"
        and (code := _etf_code(row.get("symbol") or row.get("code")))
    }
    by_code = {}
    for code in sorted(rows.keys() | candidates.keys()):
        row = rows.get(code) or {}
        candidate = candidates.get(code) or {}
        spot = candidate.get("discovery_spot") or {}
        quality = str(row.get("quality_status") or "").upper()
        row_price = _decimal(row.get("close"))
        spot_price = _decimal(spot.get("price"))
        if quality in {"PASS", "READY", "DEGRADED"} and row_price is not None and row_price > 0:
            price = row_price
            source = "BOUND_SNAPSHOT_ROW"
            provider_time = row.get("effective_market_time_beijing") or row.get("as_of_beijing")
        elif spot_price is not None and spot_price > 0 and spot.get("provider_timestamp") not in (None, ""):
            price = spot_price
            source = "BOUND_DISCOVERY_SPOT"
            provider_time = spot.get("provider_timestamp")
        else:
            price = None
            source = "UNCONFIRMED"
            provider_time = None
        by_code[code] = {
            **_buy_unit_arithmetic(price, cash),
            "reference_source": source,
            "reference_provider_time": provider_time,
            "executable_price_confirmed": False,
        }
    return {
        "read_only": True,
        "standard_buy_unit_shares": _BUY_UNIT,
        "account_snapshot_id": account.get("account_snapshot_id"),
        "account_updated_at": account.get("updated_at"),
        "cash_fact_status": account.get("cash_fact_status"),
        "cash_fact_source": account.get("cash_fact_source"),
        "deployable_cash_yuan": float(cash) if cash is not None else None,
        "reserved_cash_for_settlement_yuan": account.get("reserved_cash_for_settlement"),
        "by_code": by_code,
        "boundary": "MASTER 5.1/5.2/5.4/7.2: 仅作同批价格参考下的金额与标准交易单位核算；核对券商/交易所、当前价格、账户可部署现金、费用、已合法释放资金及风险许可。不得把参考价、金额档、可核算份额当成可执行成交、机会否决或交易授权。",
    }


def refresh_pending_opportunity_from_discovery(root: Path = ROOT, discovery: dict | None = None) -> dict:
    discovery = discovery if isinstance(discovery, dict) else _load(root / "data/state/formal_discovery_current.json", {})
    market_date = str(discovery.get("market_date") or "").strip()
    node = str(discovery.get("latest_valid_node") or "").strip().lower()
    snapshot = str(discovery.get("latest_snapshot") or "").strip()
    generated = str(discovery.get("generated_at_beijing") or "").strip()
    if not market_date or not node or not snapshot or not generated:
        return {"status": "SKIPPED", "reason": "discovery_binding_incomplete"}
    path = root / "data/state/formal_opportunity_current.json"
    existing = _load(path, {}) if path.exists() else {}
    # A pulse is a new input boundary. Clear only the current decision projection;
    # historical decision artifacts remain untouched and formal decision remains
    # the sole owner of DECIDED output.
    opportunity = {
        "schema_version": "1.0",
        "layer": "OPPORTUNITY",
        "producer": "formal_opportunity_projection.py",
        "read_only": True,
        "market_date": market_date,
        "latest_valid_node": node,
        "latest_snapshot": snapshot,
        "generated_at_beijing": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "status": "PENDING_MASTER_DECISION",
        "opportunity_count": None,
        "opportunities": [],
        "decision_owner": "MASTER_FORMAL_DECISION",
        "not_zero_rule": "PENDING_MASTER_DECISION is not an opportunity count and must not be interpreted as zero",
        "source_discovery_generated_at_beijing": generated,
        "source_discovery_latest_snapshot": snapshot,
        "source_discovery_universe_identity": discovery.get("universe_identity"),
        "source_discovery_delta_identity": discovery.get("discovery_delta_identity"),
        "refresh_reason": "VERIFIED_DISCOVERY_PULSE",
        "previous_projection_status": existing.get("status") if isinstance(existing, dict) else "",
    }
    atomic_json_write(path, opportunity)
    return {"status": "REFRESHED", "market_date": market_date, "latest_valid_node": node, "source_discovery_generated_at_beijing": generated, "source_discovery_latest_snapshot": snapshot}
