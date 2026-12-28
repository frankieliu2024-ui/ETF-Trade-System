from __future__ import annotations

import json
import os
from pathlib import Path

try:
    from state_manager import atomic_json_write, now_utc, read_account_fact, read_json
except ModuleNotFoundError:
    from scripts.state_manager import atomic_json_write, now_utc, read_account_fact, read_json

ROOT = Path(os.environ.get("ETF_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()
POLICY_PATH = ROOT / "config" / "market" / "stock_monitor_policy.json"
ROLE_PATH = ROOT / "data" / "state" / "asset_roles.json"
OUTPUT_PATH = ROOT / "data" / "state" / "stock_context.json"
ETF_UNIVERSE_PATH = ROOT / "config" / "market" / "etf_monitor_universe.json"


def load_etf_codes(root: Path | None = None) -> set[str]:
    universe_root = root or ROOT
    universe_path = universe_root / "config" / "market" / "etf_monitor_universe.json"
    if not universe_path.exists() and universe_root != ROOT:
        universe_path = ROOT / "config" / "market" / "etf_monitor_universe.json"
    universe = read_json(universe_path, {})
    codes = {
        str(item.get("code", "")).strip()
        for item in (universe.get("objects") or [])
        if isinstance(item, dict) and item.get("code")
    }
    if not codes:
        raise RuntimeError("canonical ETF universe is missing or empty")
    return codes


def first(position: dict, *keys: str):
    for key in keys:
        value = position.get(key)
        if value not in (None, ""):
            return value
    return None


def normalize_code(value: object) -> str:
    if value is None:
        return ""
    text = str(value).strip().upper()
    for suffix in (".SH", ".SZ", ".BJ"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
    return text


def numeric(value: object) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def looks_like_etf(position: dict, code: str, etf_codes: set[str]) -> bool:
    security_type = str(first(position, "security_type", "asset_type", "type", "instrument_type") or "").upper()
    name = str(first(position, "name", "security_name", "instrument_name") or "")
    return code in etf_codes or "ETF" in security_type or "ETF" in name.upper()

def looks_like_other_account_asset(position: dict, code: str) -> bool:
    """Use one canonical classifier for bonds and other non-ETF holdings."""
    asset_type = str(position.get("asset_type") or "").upper()
    security_type = str(first(position, "security_type", "instrument_type", "type") or "").upper()
    name = str(first(position, "name", "security_name", "instrument_name") or "")
    return (
        asset_type == "OTHER"
        or security_type in {"CONVERTIBLE_BOND", "BOND", "OTHER"}
        or "转债" in name
        or "可转债" in name
    )




def active_account_asset_codes(root: Path | None = None, account: dict | None = None) -> dict[str, set[str]]:
    """Return active membership using this builder's canonical ETF classifier."""
    root = root or ROOT
    account = account if account is not None else read_account_fact(root)
    etf_codes = load_etf_codes(root)
    membership = {"etf": set(), "stocks": set(), "other": set()}
    for position in account.get("positions") or []:
        if not isinstance(position, dict): continue
        code = normalize_code(first(position, "code", "symbol", "security_code", "instrument_code"))
        quantity = numeric(first(position, "quantity", "qty", "position", "shares", "volume"))
        if not code or quantity is None or quantity <= 0: continue
        # Explicit ETF identity in the account fact takes precedence over
        # name-based convertible-bond heuristics (e.g. 转债ETF).
        if looks_like_etf(position, code, etf_codes):
            membership["etf"].add(code)
        elif looks_like_other_account_asset(position, code):
            membership["other"].add(code)
        else:
            membership["stocks"].add(code)
    return membership

def position_metric(position: dict, current_key: str, legacy_key: str, default: float = 0.0) -> float:
    """Read current account fields first, retaining explicit legacy compatibility."""
    value = first(position, current_key, legacy_key)
    parsed = numeric(value)
    return default if parsed is None else parsed


def _canonical_market_quotes(root: Path) -> tuple[str, dict[str, dict], dict]:
    """Read the single current market snapshot for derived position views.

    Account facts own quantity/cost/cash.  They do not own the current intraday
    price.  Keeping this lookup here gives every managed-position consumer the
    same price source without mutating account_fact.json.
    """
    current_path = root / "data" / "state" / "CURRENT.json"
    current = read_json(current_path, {})
    snapshot_ref = str(current.get("latest_snapshot") or "").strip()
    if not snapshot_ref:
        return "", {}, {}
    snapshot = read_json(root / snapshot_ref, {})
    quality = str(snapshot.get("quality_status") or "").upper()
    if quality not in {"PASS", "DEGRADED"}:
        return snapshot_ref, {}, snapshot
    rows = {
        str(row.get("symbol") or "").strip(): row
        for row in (snapshot.get("rows") or [])
        if isinstance(row, dict) and str(row.get("symbol") or "").strip()
    }
    return snapshot_ref, rows, snapshot


def build_managed_position_projection(root: Path | None = None, account: dict | None = None) -> dict:
    """Build the single managed-position set used by sell/lifecycle review.

    Every positive account position is managed.  ETF opportunity discovery remains
    a separate ETF-universe concern; non-ETF positions are never promoted to
    opportunity candidates by this projection.
    """
    root = root or ROOT
    account = account if account is not None else read_account_fact(root)
    etf_codes = load_etf_codes(root)
    snapshot_ref, market_rows, market_snapshot = _canonical_market_quotes(root)
    fixed_metrics = read_json(root / "data" / "state" / "fixed_ratio_position_metrics.json", {})
    fixed_positions = fixed_metrics.get("positions") if isinstance(fixed_metrics, dict) else {}
    positions = []
    seen_codes: set[str] = set()
    for position in account.get("positions") or []:
        if not isinstance(position, dict):
            continue
        code = normalize_code(first(position, "code", "symbol", "security_code", "instrument_code"))
        quantity = numeric(first(position, "quantity", "qty", "position", "shares", "volume"))
        if not code or quantity is None or quantity <= 0 or code in seen_codes:
            continue
        seen_codes.add(code)
        is_etf = looks_like_etf(position, code, etf_codes)
        code_price = market_rows.get(code)
        if isinstance(code_price, dict) and code_price.get("close") is not None:
            current_price = numeric(code_price.get("close"))
            price_source = "CURRENT.latest_snapshot"
            price_as_of = str(code_price.get("as_of_beijing") or market_snapshot.get("captured_at_beijing") or "")
            price_quality = str(code_price.get("quality_status") or market_snapshot.get("quality_status") or "")
        elif is_etf and snapshot_ref:
            current_price = None
            price_source = "CURRENT.latest_snapshot_MISSING_OBJECT"
            price_as_of = ""
            price_quality = str(market_snapshot.get("quality_status") or "")
        else:
            current_price = position_metric(position, "current_price", "last_price")
            price_source = "ACCOUNT_FACT_FALLBACK_NO_CURRENT_QUOTE"
            price_as_of = ""
            price_quality = ""
        market_value = numeric(first(position, "market_value", "value", "position_value"))
        pnl = position_metric(position, "pnl", "holding_pnl")
        pnl_pct = position_metric(position, "pnl_pct", "holding_pnl_pct")
        if current_price is not None:
            market_value = current_price * quantity
            cost = numeric(first(position, "cost", "cost_price"))
            if cost is not None and cost > 0:
                pnl = (current_price - cost) * quantity
                pnl_pct = (current_price - cost) / cost * 100
        fixed = fixed_positions.get(code) if isinstance(fixed_positions, dict) else {}
        current_pct = pnl_pct if pnl_pct is not None else None
        high_water = numeric(fixed.get("high_water_return_pct")) if isinstance(fixed, dict) else None
        protection_started = high_water is not None and high_water >= 5.0
        drawdown = (high_water - current_pct) if protection_started and current_pct is not None else None
        threshold = 5.0 if protection_started and high_water >= 15.0 else (3.0 if protection_started else None)
        positions.append({
            "code": code,
            "name": str(first(position, "name", "security_name", "instrument_name") or code),
            "quantity": quantity,
            "available_quantity": numeric(first(position, "available_quantity", "available_qty")),
            "asset_class": "ETF" if is_etf else "ACCOUNT_STOCK",
            "management_scope": "HELD_ETF" if is_etf else "ACCOUNT_STOCK",
            "role": str(first(position, "role", "asset_role") or ""),
            "origin": str(first(position, "origin", "origin_type", "source_origin") or ""),
            "current_price": current_price,
            "market_value": market_value,
            "pnl": pnl,
            "pnl_pct": pnl_pct,
            "fixed_ratio_risk": {
                "high_water_return_pct": high_water,
                "high_water_at": fixed.get("high_water_at") if isinstance(fixed, dict) else "",
                "protection_started": protection_started,
                "drawdown_pct": drawdown,
                "applicable_drawdown_threshold_pct": threshold,
                "stop_loss_triggered": current_pct is not None and current_pct <= -5.0,
                "profit_taking_triggered": bool(protection_started and drawdown is not None and threshold is not None and drawdown >= threshold),
                "source": "data/state/fixed_ratio_position_metrics.json" if isinstance(fixed, dict) and fixed else "UNAVAILABLE",
            },
            "market_snapshot": snapshot_ref,
            "market_as_of_beijing": price_as_of,
            "market_quality_status": price_quality,
            "price_source": price_source,
            "source": "account_fact.positions+CURRENT.latest_snapshot" if price_source == "CURRENT.latest_snapshot" else "account_fact.positions",
        })
    return {
        "status": str(account.get("status") or "MISSING"),
        "account_updated_at": str(account.get("updated_at") or ""),
        "positions": positions,
        "codes": [item["code"] for item in positions],
        "opportunity_scope": "ETF_UNIVERSE_ONLY",
        "market_snapshot": snapshot_ref,
        "market_snapshot_quality_status": str(market_snapshot.get("quality_status") or "") if isinstance(market_snapshot, dict) else "",
        "decision_boundary": "仅用于当前持仓生命周期、持仓管理、降低风险、退出和资本效率比较；非ETF账户资产不得进入观察/Trial/Confirm候选。",
    }


def validate_managed_position_market_alignment(projection: dict) -> list[str]:
    """Return ETF holdings that lack a quote from the bound current snapshot."""
    errors = []
    for position in projection.get("positions") or []:
        if str(position.get("asset_class") or "").upper() != "ETF":
            continue
        if position.get("price_source") != "CURRENT.latest_snapshot":
            errors.append(str(position.get("code") or "UNKNOWN"))
    return errors


def build() -> dict:
    account = read_account_fact(ROOT)
    etf_codes = load_etf_codes()
    policy = read_json(POLICY_PATH, {})
    role_memory = read_json(ROLE_PATH, {"roles": {}})
    roles = role_memory.get("roles", {}) if isinstance(role_memory, dict) else {}

    ipo_base_stocks = []
    ipo_allotment_stocks = []
    unclassified_stocks = []
    detected_non_etf_stocks = []

    for position in account.get("positions", []) or []:
        if not isinstance(position, dict):
            continue
        code = normalize_code(first(position, "code", "symbol", "security_code", "instrument_code"))
        if not code:
            continue
        quantity = numeric(first(position, "quantity", "qty", "position", "shares", "volume"))
        if quantity is not None and quantity <= 0:
            continue
        security_type = str(first(position, "security_type", "asset_type", "type", "instrument_type") or "").upper()
        # Convertible bonds and other non-stock account assets remain in the
        # account fact, but must not enter the stock runtime membership check.
        # Their presence must not block market recovery or formal ETF analysis.
        is_other_account_asset = looks_like_other_account_asset(position, code)
        if is_other_account_asset or looks_like_etf(position, code, etf_codes):
            continue

        item = {
            "code": code,
            "name": str(first(position, "name", "security_name", "instrument_name") or roles.get(code, {}).get("name", "")),
            "quantity": quantity,
            "market_value": numeric(first(position, "market_value", "value", "position_value")),
            "role": str(first(position, "role", "asset_role") or roles.get(code, {}).get("role", "UNCLASSIFIED_STOCK")),
            "role_status": str(first(position, "role_status", "asset_role_status") or roles.get(code, {}).get("status", "UNCONFIRMED")),
            "source": "account_fact.positions",
        }
        detected_non_etf_stocks.append(item)
        origin = str(first(position, "origin", "origin_type", "source_origin") or "").strip()
        origin_fact = str(first(position, "origin_fact", "origin_evidence", "source_fact") or "").strip()
        item["origin"] = origin
        item["origin_fact"] = origin_fact
        canonical_role = item["role"].strip().upper()
        normalized_role = canonical_role in {"IPO_BASE_STOCK", "上交所打新底仓", "深交所打新底仓"}
        is_confirmed_ipo_base = normalized_role and item["role_status"] in {"CONFIRMED", "UNCONFIRMED", ""}
        is_confirmed_ipo_allotment = origin == "IPO_ALLOTMENT_ORIGIN"
        if is_confirmed_ipo_base:
            ipo_base_stocks.append(item)
        elif is_confirmed_ipo_allotment:
            ipo_allotment_stocks.append(item)
        else:
            unclassified_stocks.append(item)

    monitored_account_stocks = []
    seen_codes = set()
    for item in ipo_base_stocks + ipo_allotment_stocks:
        if item["code"] not in seen_codes:
            monitored_account_stocks.append(item)
            seen_codes.add(item["code"])

    current = read_json(ROOT / "data" / "state" / "CURRENT.json", {})
    health = read_json(ROOT / "data" / "state" / "runtime_health.json", {})
    return {
        "generated_at": now_utc(),
        "source_market_snapshot": current.get("latest_snapshot", ""),
        "source_market_snapshot_captured_at_beijing": current.get("captured_at", "") or health.get("captured_at_beijing", ""),
        "source_workflow_run_id": str(health.get("workflow_run_id", "") or ""),
        "account_fact_status": account.get("status", "MISSING"),
        "account_updated_at": account.get("updated_at", ""),
        "default_stock_layer": {
            "mode": "DYNAMIC_FROM_CURRENT_ACCOUNT",
            "ipo_base_stocks": ipo_base_stocks,
            "ipo_allotment_stocks": ipo_allotment_stocks,
            "monitored_account_stocks": monitored_account_stocks,
            "unclassified_stocks": unclassified_stocks,
            "detected_non_etf_stocks": detected_non_etf_stocks,
            "rule": "默认个股监测只来自当前账户实际持有的非ETF个股。已确认IPO_BASE_STOCK及账户事实可追溯的IPO_ALLOTMENT_ORIGIN进入默认监测；真正未知来源的个股只提示一次分类，不猜测用途。数量归零后退出当前监测。",
        },
        "conditional_industry_observation": {
            "mode": "QUERY_TIME_DYNAMIC_DISCOVERY",
            "persistent_fixed_list": False,
            "markets": policy.get("conditional_industry_observation", {}).get("markets", []),
            "rule": policy.get("conditional_industry_observation", {}).get("selection_rule", ""),
            "decision_boundary": policy.get("conditional_industry_observation", {}).get("decision_boundary", ""),
            "time_alignment_required": True,
            "current_objects": [],
            "note": "产业链个股由当前ETF/行业假设临时发现和调用，不维护三星、海力士或任何A股/美股公司的固定日常名单。",
        },
        "needs_role_confirmation": bool(unclassified_stocks),
        "read_only": True,
    }


def main() -> None:
    context = build()
    atomic_json_write(OUTPUT_PATH, context)
    print(json.dumps({
        "ok": True,
        "account_fact_status": context["account_fact_status"],
        "ipo_base_count": len(context["default_stock_layer"]["ipo_base_stocks"]),
        "ipo_allotment_count": len(context["default_stock_layer"]["ipo_allotment_stocks"]),
        "monitored_account_stock_count": len(context["default_stock_layer"]["monitored_account_stocks"]),
        "unclassified_count": len(context["default_stock_layer"]["unclassified_stocks"]),
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
