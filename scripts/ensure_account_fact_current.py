from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path


SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")


def is_trading_day(root: Path, market_date: str) -> bool:
    calendar = json.loads(
        (root / "config/market/a_share_trading_calendar_2026.json").read_text(encoding="utf-8")
    )
    if market_date in set(calendar.get("closed_dates") or []):
        return False
    weekday = datetime.fromisoformat(market_date).weekday()
    return weekday < 5


def ensure_account_fact_current(root: Path, market_date: str | None = None) -> dict:
    path = root / "data/state/account_fact.json"
    account = json.loads(path.read_text(encoding="utf-8"))
    now = datetime.now(SHANGHAI)
    today = market_date or now.date().isoformat()
    result = {
        "status": "SKIPPED",
        "market_date": today,
        "changed": False,
        "reason": "",
        "unlocked_codes": [],
        "case_projection_repaired": [],
    }

    if not is_trading_day(root, today):
        result["reason"] = "not_a_share_trading_day"
        return result

    positions = account.get("positions")
    if not isinstance(positions, list):
        result["reason"] = "positions_missing"
        return result

    rollover_date = str(account.get("availability_rollover_market_date") or "").strip()
    last_confirmed = str(account.get("last_confirmed_market_date") or "").strip()
    if rollover_date == today:
        result["reason"] = "already_rolled_for_market_date"
        return result
    if last_confirmed and last_confirmed >= today:
        result["reason"] = "account_fact_already_current_or_newer"
        return result

    changed = False
    unlocked = []
    for position in positions:
        if not isinstance(position, dict):
            continue
        asset_type = str(position.get("asset_type") or "").upper()
        if asset_type not in {"ETF", "STOCK", "FUND"}:
            continue
        try:
            quantity = float(position.get("quantity") or 0)
            available = float(position.get("available_quantity") or 0)
        except (TypeError, ValueError):
            continue
        if quantity <= available:
            continue
        code = str(position.get("code") or position.get("symbol") or "").strip()
        if not code:
            continue
        position["available_quantity"] = int(quantity) if quantity.is_integer() else quantity
        unlocked.append(code)
        changed = True

    # Account preflight is also the existing market-snapshot handoff for
    # confirmed trade facts. Repair only rows whose immutable TRADE_EVENT is
    # executed, currently lacks CASE ownership, and can be resolved by the
    # canonical transaction-index projection. Do not replay every trade or
    # create a second maintenance chain.
    repaired_cases = []
    repair_error = ""
    try:
        try:
            from process_state_sync_request import sync_experience_transaction_index
            from formal_document_structure import case_ownership_is_pending
        except ModuleNotFoundError:
            from scripts.process_state_sync_request import sync_experience_transaction_index
            from scripts.formal_document_structure import case_ownership_is_pending
        trade_dir = root / "events" / "trades"
        experience_path = root / "ETF交易复盘与经验库_2026.md"
        experience = experience_path.read_text(encoding="utf-8") if experience_path.exists() else ""
        for trade_path in sorted(trade_dir.glob("*.json")) if trade_dir.exists() else []:
            trade = json.loads(trade_path.read_text(encoding="utf-8"))
            if str(trade.get("execution_status") or "").upper() != "EXECUTED":
                continue
            event_id = str(trade.get("event_id") or "").strip()
            if not event_id or str(trade.get("confirmed_at_beijing") or trade.get("executed_at_beijing") or "")[:10] > today:
                continue
            marker = f"TRADE_EVENT:{event_id}"
            row = next((line for line in experience.splitlines() if marker in line), "")
            if not row or "CASE-" in row or case_ownership_is_pending(row):
                continue
            before = experience
            sync_experience_transaction_index(trade)
            experience = experience_path.read_text(encoding="utf-8")
            if experience != before and "CASE-" in next((line for line in experience.splitlines() if marker in line), ""):
                repaired_cases.append(event_id)
    except (OSError, ValueError, TypeError, ImportError) as exc:
        # Availability rollover must remain independent, but never hide the
        # projection failure from the maintenance readback.
        repaired_cases = []
        repair_error = f"{type(exc).__name__}: {exc}"

    account["availability_rollover_market_date"] = today
    account["availability_rollover_at_beijing"] = now.isoformat(timespec="seconds")
    account["availability_rollover_source"] = "MARKET_SNAPSHOT_PREflight_T_PLUS_1"
    if changed:
        path.write_text(json.dumps(account, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    result.update(
        {
            "status": "UPDATED" if changed else "NOOP",
            "changed": changed,
            "reason": "t_plus_1_unlocked" if changed else "no_locked_positions",
            "unlocked_codes": unlocked,
            "case_projection_repaired": repaired_cases,
            "case_projection_repair_error": repair_error,
        }
    )
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--market-date", default="")
    args = parser.parse_args()
    root = Path.cwd().resolve()
    result = ensure_account_fact_current(root, args.market_date or None)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
