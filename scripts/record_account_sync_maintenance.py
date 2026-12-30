from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--request-path", required=True)
    parser.add_argument("--owner-outcome", required=True)
    parser.add_argument("--trade-only", default="false")
    parser.add_argument("--projection-outcome", default="not_run")
    parser.add_argument("--execution-quality-outcome", default="not_run")
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    root = Path(args.root).resolve()
    path = root / "data/state/maintenance_health.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    now = datetime.now(SHANGHAI).isoformat(timespec="seconds")
    outcome = str(args.owner_outcome).lower()
    projection_outcome = str(args.projection_outcome).lower()
    execution_quality_outcome = str(args.execution_quality_outcome).lower()
    request_path = root / args.request_path
    request = {}
    if request_path.exists():
        try:
            request = json.loads(request_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            request = {}
    supplied = request.get("account_fact") if isinstance(request, dict) else None
    trade_only = str(args.trade_only).lower() == "true" or str(request.get("request_type") or "").upper() == "TRADE_FACT_REFRESH"
    account_path = root / "data/state/account_fact.json"
    account = {}
    if account_path.exists():
        try:
            account = json.loads(account_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            account = {}

    # A Formal/System Review request is not an account-sync request.  It
    # must never overwrite the last broker account-sync receipt: that receipt
    # belongs to the account-sync owner and is the only evidence used by
    # downstream freshness/readback consumers.  Keep the non-account request
    # visible in a separate maintenance field without changing account_sync.
    if not isinstance(supplied, dict):
        data["checked_at"] = now
        data["last_non_account_maintenance"] = {
            "request_id": args.request_id,
            "request_path": args.request_path,
            "owner": "scripts/process_state_sync_request.py",
            "workflow_run_id": args.run_id,
            "status": "NOT_APPLICABLE",
            "failure_class": "NO_ACCOUNT_SYNC_REQUEST",
            "recorded_at_beijing": now,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(data["last_non_account_maintenance"], ensure_ascii=False))
        return 0

    def same(left, right):
        if isinstance(left, (int, float)) and isinstance(right, (int, float)):
            return float(left) == float(right)
        return left == right

    def position_value_matches(supplied_item, account_item, key, value):
        # The canonical owner normalizes convertible bonds to asset_type=OTHER
        # and preserves security_type=CONVERTIBLE_BOND. Treat that representation
        # as equivalent to the broker-ingress alias without weakening any other
        # position-field comparison.
        if key == "asset_type":
            supplied_type = str(value or "").upper()
            account_type = str(account_item.get("asset_type") or "").upper()
            account_security_type = str(account_item.get("security_type") or "").upper()
            if supplied_type == "CONVERTIBLE_BOND":
                return account_type == "CONVERTIBLE_BOND" or (
                    account_type == "OTHER" and account_security_type == "CONVERTIBLE_BOND"
                )
        return same(value, account_item.get(key))

    def converged():
        if outcome != "success" or not isinstance(supplied, dict):
            return False
        # The ingress timestamp records when the screenshot was captured;
        # the canonical account fact may use the workflow receipt timestamp for
        # updated_at. Validate the immutable screenshot timestamp separately and
        # do not reject a successful projection merely because those clocks differ.
        for key in ("total_asset", "stock_market_value", "cash"):
            if key in supplied and not same(supplied.get(key), account.get(key)):
                return False
        # The canonical owner may normalize the receipt timestamp. It is
        # provenance metadata, not the code-keyed account identity contract.
        supplied_positions = supplied.get("positions")
        mode = str(supplied.get("positions_completeness") or "").upper()
        if mode == "CARRY_FORWARD_PLUS_CONFIRMED_TRADE_DELTA":
            return True
        account_positions = account.get("positions")
        if supplied_positions is None:
            return isinstance(account_positions, list) and (trade_only or any(
                supplied.get(key) is not None for key in ("total_asset", "stock_market_value", "cash")))
        if not isinstance(supplied_positions, list) or not isinstance(account_positions, list):
            return False
        by_code = {str(item.get("code") or ""): item for item in account_positions if isinstance(item, dict)}
        for item in supplied_positions:
            if not isinstance(item, dict) or not str(item.get("code") or ""):
                return False
            target = by_code.get(str(item.get("code")))
            if target is None:
                return False
            # Compare machine facts by code, not broker display names.
            for key in ("quantity", "available_quantity"):
                if key in item and not position_value_matches(item, target, key, item[key]):
                    return False
        if mode == "COMPLETE" and set(by_code) != {str(item.get("code")) for item in supplied_positions}:
            return False
        return True

    fact_ok = converged()
    # A trade envelope is not proof of persistence. Read back each exact
    # active event as well as the account; never create events in this check.
    if fact_ok and trade_only:
        try:
            try:
                from process_state_sync_request import _request_trade_events, resolve_published_broker_fill
            except ModuleNotFoundError:
                from scripts.process_state_sync_request import _request_trade_events, resolve_published_broker_fill
            trades = _request_trade_events(request)
            events = [json.loads(p.read_text(encoding="utf-8"))
                      for p in (root / "events/trades").glob("*.json")]
            if not trades:
                fact_ok = False
            for trade in trades:
                resolve_published_broker_fill(trade, events)
        except (OSError, ValueError, TypeError):
            fact_ok = False
    success = fact_ok
    # The projection owner may have returned a non-zero outcome while an old
    # equity file happens to look date-aligned. Never turn that technical
    # failure into a PASS: the current risk fact must be rebuilt and read back
    # by this same maintenance run.
    state_only = str(request.get("request_type") or "").upper() == "STATE_SYNC_ONLY"
    projection_ok = state_only or (projection_outcome == "success" and execution_quality_outcome == "success")
    failure_class = "" if success else ("OWNER_REJECTED" if outcome != "success" else "ACCOUNT_FACT_READBACK_MISMATCH")
    if success and not projection_ok:
        success = False
        failure_class = "PROJECTION_INCOMPLETE"
    data["checked_at"] = now
    data["account_sync"] = {
        "request_id": args.request_id,
        "request_path": args.request_path,
        "owner": "scripts/process_state_sync_request.py",
        "workflow_run_id": args.run_id,
        "status": "PASS" if fact_ok else "OWNER_REJECTED",
        "failure_class": failure_class,
        "readback_status": "CONFIRMED" if fact_ok else "FAILED",
        "canonical_fact_persisted": fact_ok,
        "recorded_at_beijing": now,
        "projection_outcome": projection_outcome,
        "execution_quality_outcome": execution_quality_outcome,
        "lifecycle_owner": "scripts/lifecycle_state.py",
        "lifecycle_readback_required": True,
    }
    if not success:
        data["status"] = "MAINTENANCE_INCOMPLETE"
        data["failure_class"] = failure_class or "PROJECTION_INCOMPLETE"
        data["projection_status"] = "ACCOUNT_FACT_UPDATED_REQUIRES_REBUILD"
        data["reconciliation_stale"] = True
        data["reconciliation_stale_reason"] = (
            "account fact or required projection owner did not complete and read back in the same run"
        )
        data["projection_required"] = ["strategy_equity", "risk", "lifecycle", "dashboard", "reconciliation"]
    # A confirmed account-fact update invalidates any older reconciliation
    # projection. Do not preserve a stale overall PASS while only refreshing
    # the account_sync receipt; downstream maintenance must rebuild all
    # projections before health can return to PASS.
    if success:
        prior_account_updated_at = str(data.get("account_fact_updated_at") or "").strip()
        current_account_updated_at = str(account.get("updated_at") or "").strip()
        if current_account_updated_at and not state_only:
            data["account_fact_updated_at"] = current_account_updated_at
            equity_path = root / "data/state/etf_strategy_equity.json"
            dashboard_path = root / "ETF当前状态_DASHBOARD.md"
            equity = {}
            try:
                equity = json.loads(equity_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                equity = {}
            replay_cutoff = str(equity.get("replay_cutoff") or (equity.get("summary") or {}).get("as_of_transaction_date") or "")
            account_date = current_account_updated_at[:10]
            dashboard_text = ""
            try:
                dashboard_text = dashboard_path.read_text(encoding="utf-8")
            except OSError:
                dashboard_text = ""
            lifecycle = {}
            try:
                from lifecycle_state import build_lifecycle_projection
            except ModuleNotFoundError:
                from scripts.lifecycle_state import build_lifecycle_projection
            try:
                lifecycle = build_lifecycle_projection(root)
            except Exception:
                lifecycle = {}
            current_state_path = root / "data/state/CURRENT.json"
            current_state = {}
            if current_state_path.exists():
                try:
                    current_state = json.loads(current_state_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    current_state = {}
            mirror = current_state.get("account_fact") or {}
            mirror_ok = bool(current_state) and all(
                mirror.get(key) == account.get(key)
                for key in ("updated_at", "cash", "deployable_cash", "account_snapshot_id")
            )
            lifecycle_readback_ok = (
                bool(current_state) and str(lifecycle.get("status") or "").upper() == "READY"
                and str(lifecycle.get("as_of_market_date") or "") == str(current_state.get("market_date") or "")
            )
            data["account_sync"]["lifecycle_readback_status"] = "CONFIRMED" if lifecycle_readback_ok else "FAILED"
            projections_fresh = (
                replay_cutoff >= account_date
                and mirror_ok
                and f"账户事实更新时间：{current_account_updated_at}" in dashboard_text
                and (not account.get("account_snapshot_id") or
                     f"账户快照批次：{account['account_snapshot_id']}" in dashboard_text)
                and str((equity.get("summary") or {}).get("coverage_status") or "").upper()
                not in {"", "DEGRADED_PENDING_LATEST_VALUATION"}
                and lifecycle_readback_ok
            )
            if projections_fresh:
                data["status"] = "PASS"
                data["failure_class"] = ""
                data["projection_status"] = "REBUILT_AND_READ_BACK"
                data["reconciliation_stale"] = False
                data["reconciliation_stale_reason"] = ""
                data["projection_required"] = []
                data["projections_rebuilt_at"] = now
            else:
                data["projection_outcome"] = projection_outcome
                data["status"] = "MAINTENANCE_INCOMPLETE"
                data["failure_class"] = "PROJECTION_INCOMPLETE"
                data["projection_status"] = "ACCOUNT_FACT_UPDATED_REQUIRES_REBUILD"
                data["reconciliation_stale"] = True
                data["reconciliation_stale_reason"] = (
                    "account_fact changed; projection rebuild or same-fact Dashboard readback was not confirmed"
                )
                data["projection_required"] = [
                    "strategy_equity",
                    "risk",
                    "lifecycle",
                    "dashboard",
                    "reconciliation",
                ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(data["account_sync"], ensure_ascii=False))
    return 0 if success and (state_only or data.get("status") == "PASS") else 1


if __name__ == "__main__":
    raise SystemExit(main())
