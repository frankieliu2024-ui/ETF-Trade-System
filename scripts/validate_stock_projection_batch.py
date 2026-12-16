from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

try:
    from build_stock_context import active_account_asset_codes
except ModuleNotFoundError:
    from scripts.build_stock_context import active_account_asset_codes

ROOT = Path(__file__).resolve().parents[1]


def read(path: str):
    file_path = ROOT / path
    if not file_path.is_file():
        raise ValueError(f"missing required projection: {path}")
    return json.loads(file_path.read_text(encoding="utf-8"))


def parse(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def validate_projection(
    current: dict,
    health: dict,
    stock_context: dict,
    market: dict,
    snapshot: dict,
    account: dict,
    expected_stock_codes: set[str],
) -> dict:
    """Validate the account-stock projection against its canonical account input."""
    expected_snapshot = str(current.get("latest_snapshot") or "").strip()
    if not expected_snapshot:
        raise ValueError("CURRENT has no latest_snapshot")
    for name, projection in (
        ("stock_context", stock_context),
        ("stock_market_context", market),
    ):
        if str(projection.get("source_market_snapshot") or "").strip() != expected_snapshot:
            raise ValueError(f"{name} is not bound to CURRENT latest_snapshot")

    run_id = str(health.get("workflow_run_id") or "").strip()
    source_run = str(market.get("source_workflow_run_id") or "").strip()
    if run_id and source_run and run_id != source_run:
        raise ValueError("stock_market_context workflow_run_id mismatch")

    if str(account.get("status") or "").upper() != "VALID":
        raise ValueError("canonical account fact is not VALID")
    if not isinstance(account.get("positions"), list):
        raise ValueError("canonical account fact positions are missing or invalid")

    layer = stock_context.get("default_stock_layer") or {}
    detected = layer.get("detected_non_etf_stocks") or []
    context_codes = {
        str(item.get("code") or "").strip().upper()
        for item in detected
        if isinstance(item, dict) and item.get("code")
    }
    if context_codes != expected_stock_codes:
        raise ValueError(
            "stock_context account membership mismatch: "
            f"expected={sorted(expected_stock_codes)} actual={sorted(context_codes)}"
        )

    objects = market.get("objects")
    if not isinstance(objects, dict):
        raise ValueError("stock_market_context.objects must be an object")
    actual_codes = {str(code).strip().upper() for code in objects}
    if actual_codes != expected_stock_codes:
        raise ValueError(
            "stock_market_context account coverage mismatch: "
            f"missing={sorted(expected_stock_codes - actual_codes)} "
            f"unexpected={sorted(actual_codes - expected_stock_codes)}"
        )

    quality = str(market.get("quality_status") or "").upper()
    if not expected_stock_codes and quality != "EMPTY":
        raise ValueError("zero monitored account stocks require quality_status=EMPTY")
    if expected_stock_codes and quality == "EMPTY":
        raise ValueError("nonempty monitored account stocks cannot have quality_status=EMPTY")

    market_date = str(snapshot.get("market_date") or current.get("market_date") or "").strip()
    for code, row in objects.items():
        if not isinstance(row, dict):
            raise ValueError(f"stock_market_context row is not an object: {code}")
        stamp = parse(row.get("as_of_beijing"))
        if stamp is None or stamp.strftime("%Y-%m-%d") != market_date:
            raise ValueError(f"stock quote date is not aligned to current market date: {code}")

    return {
        "status": "PASS",
        "snapshot": expected_snapshot,
        "market_date": market_date,
        "object_count": len(objects),
        "expected_object_count": len(expected_stock_codes),
    }


def main() -> int:
    current = read("data/state/CURRENT.json")
    health = read("data/state/runtime_health.json")
    stock_context = read("data/state/stock_context.json")
    market = read("data/state/stock_market_context.json")
    snapshot = read(str(current.get("latest_snapshot") or ""))
    account = read("data/state/account_fact.json")
    if str(account.get("status") or "").upper() != "VALID":
        raise SystemExit("canonical account fact is not VALID")
    if not isinstance(account.get("positions"), list):
        raise SystemExit("canonical account fact positions are missing or invalid")
    expected_stock_codes = active_account_asset_codes(ROOT, account)["stocks"]
    try:
        result = validate_projection(
            current,
            health,
            stock_context,
            market,
            snapshot,
            account,
            expected_stock_codes,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
