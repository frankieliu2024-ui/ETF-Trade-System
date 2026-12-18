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
