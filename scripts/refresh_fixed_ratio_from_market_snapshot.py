from __future__ import annotations

import argparse
import copy
import json
import math
import re
import subprocess
from datetime import datetime
import sys
from pathlib import Path

try:
    from fixed_ratio_position_metrics import STATE_PATH, refresh_fixed_ratio_metrics, risk_quote_evidence
    from state_manager import atomic_json_write
except ModuleNotFoundError:
    from scripts.fixed_ratio_position_metrics import STATE_PATH, refresh_fixed_ratio_metrics, risk_quote_evidence
    from scripts.state_manager import atomic_json_write


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _account_trade_economics(account: dict) -> list[tuple]:
    """Ignore attribution-only corrections, never ignore an economic delta."""
    rows = account.get("confirmed_trades") or []
    return sorted(tuple(str(t.get(key) or "") for key in (
        "event_id", "code", "side", "quantity", "price", "executed_at_beijing",
    )) for t in rows)


def _verified_peak(root: Path, code: str, record: dict) -> dict | None:
    """Corroborate a previously published positive high-water with its quote."""
    try:
        stamp = datetime.fromisoformat(str(record["high_water_at"]))
        value = float(record["high_water_return_pct"])
        cost = float(record["baseline_cost"])
        if stamp.tzinfo is None or not (math.isfinite(value) and math.isfinite(cost) and cost > 0 and value > 0):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    # Older writers stored the capture time; new writers store effective time.
    # First inspect the exact capture file, then same-day retained files.
    candidates = [root / "data/market/snapshots" / stamp.strftime("%Y-%m-%d_%H%M%S.json")]
    candidates += sorted((root / "data/market/snapshots").glob(stamp.strftime("%Y-%m-%d_") + "*.json"))
    for path in dict.fromkeys(candidates):
        if not path.is_file():
            continue
        snapshot = load(path)
        row = next((r for r in snapshot.get("rows", []) if str(r.get("symbol") or "").split(".")[0] == code), None)
        if not row:
            continue
        evidence = risk_quote_evidence(row, snapshot)
        try:
            matching_clock = stamp in (
                datetime.fromisoformat(str(snapshot.get("captured_at_beijing") or "")),
                datetime.fromisoformat(str(evidence.get("effective_as_of") or "")),
            )
            observed_return = (float(row["close"]) - cost) / cost * 100
        except (TypeError, ValueError, KeyError):
            continue
        if evidence.get("eligible") and matching_clock and math.isclose(value, observed_return, abs_tol=1e-7):
            return {"snapshot_path": path.relative_to(root).as_posix(), "effective_as_of": evidence["effective_as_of"],
                    "price": row["close"]}
    return None


def restore_verified_prior_peaks(root: Path, *, prior_state: dict, prior_account: dict,
                                 current_state: dict, account: dict) -> tuple[dict, dict]:
    """Explicit same-batch recovery only; no fabricated peak or trade replay.

    Current account ID/economics, code/quantity/cost, active status, and
    retained market evidence are required. Missing evidence is a skip, not
    zero, and recovered highs never replace an equal or higher current high.
    """
    same_batch = prior_account.get("account_snapshot_id") and prior_account.get("account_snapshot_id") == account.get("account_snapshot_id")
    if not same_batch or _account_trade_economics(prior_account) != _account_trade_economics(account):
        raise ValueError("prior account batch or economic trades differ; reassess recovery")
    result = copy.deepcopy(current_state)
    # A newer canonical fill can land before a new account screenshot. Do not
    # restore any affected position from the older batch in that interval.
    new_fill_codes = set()
    cutoff = str(prior_account.get("updated_at") or prior_account.get("account_snapshot_observed_at") or "")
    if cutoff:
        prior_time = datetime.fromisoformat(cutoff)
        for path in (root / "events/trades").glob("*.json"):
            event = load(path)
            if (event.get("execution_status") != "EXECUTED"
                    or event.get("replay_semantics") == "FACT_ENRICHMENT_ONLY"):
                continue
            stamp = event.get("executed_at_beijing") or event.get("executed_at")
            if stamp and datetime.fromisoformat(str(stamp)) > prior_time:
                new_fill_codes.add(str(event.get("code") or ""))
    before = {str(p.get("code")): p for p in prior_account.get("positions", [])}
    current = {str(p.get("code")): p for p in account.get("positions", [])}
    repaired, skipped = {}, {}
    for code, record in result.get("positions", {}).items():
        old = (prior_state.get("positions") or {}).get(code) or {}
        a, b = before.get(code) or {}, current.get(code) or {}
        if (old.get("lifecycle_status") != "ACTIVE" or record.get("lifecycle_status") != "ACTIVE"
                or not a or not b or not b.get("quantity") or old.get("lifecycle_id") == record.get("lifecycle_id")):
            continue
        if code in new_fill_codes:
            skipped[code] = "NEW_CANONICAL_FILL_AFTER_PRIOR_ACCOUNT"
            continue
        if (a.get("quantity") != b.get("quantity") or a.get("cost") != b.get("cost")
                or old.get("last_quantity") != record.get("last_quantity")
                or record.get("last_quantity") != b.get("quantity")
                or not old.get("lifecycle_id")):
            skipped[code] = "POSITION_OR_ECONOMIC_BASELINE_CHANGED"
            continue
        cost_changed = old.get("baseline_cost") != record.get("baseline_cost")
        try:
            old_start = datetime.fromisoformat(str(old["baseline_at"]))
            new_start = datetime.fromisoformat(str(record["baseline_at"]))
            old_high = float(old["high_water_return_pct"])
            current_high = float(record["high_water_return_pct"])
            if old_start >= new_start or not (math.isfinite(old_high) and math.isfinite(current_high)):
                continue
        except (KeyError, TypeError, ValueError):
            continue
        # A new lifecycle cannot be inferred from an identical account snapshot.
        # A corrected weighted cost changes percentage, not the observed price.
        # Require independently corroborated old price before revaluing; the
        # artificial zero floor is never treated as a price.
        old_evidence = None
        if cost_changed:
            old_evidence = _verified_peak(root, code, old)
            try:
                corrected_cost = float(record["baseline_cost"])
                if corrected_cost <= 0 or corrected_cost != float(b["cost"]) or not old_evidence:
                    raise ValueError("uncorroborated cost")
                old_high = max(0.0, (float(old_evidence["price"]) - corrected_cost) / corrected_cost * 100)
            except (TypeError, ValueError, KeyError):
                skipped[code] = "BASELINE_COST_CHANGED_REQUIRES_SEPARATE_RECONCILIATION"
                continue
        source = old if old_high > current_high else record
        source_high = max(old_high, current_high)
        evidence = (old_evidence or _verified_peak(root, code, source)) if source is old and source_high > 0 else (
            _verified_peak(root, code, record) if source_high > 0 else None
        )
        if source_high > 0 and not evidence:
            skipped[code] = "PEAK_QUOTE_NOT_CORROBORATED"
            continue
        record["lifecycle_id"] = old["lifecycle_id"]
        record["baseline_at"] = old["baseline_at"]
        record["seen_trade_event_ids"] = sorted(set(old.get("seen_trade_event_ids") or []) | set(record.get("seen_trade_event_ids") or []))
        if old_high > current_high:
            record["high_water_return_pct"] = old_high
            record["high_water_at"] = old["high_water_at"]
        if evidence:
            record["peak_price"] = evidence["price"]
            record["peak_price_basis"] = "VERIFIED_RECORDED_PEAK"
        if cost_changed:
            record["cost_revaluation_status"] = "REVALUED_VERIFIED_PRIOR_PEAK_PRICE"
        repaired[code] = {"prior_return_pct": old_high, "before_return_pct": current_high,
                          "after_return_pct": source_high, "peak_evidence": evidence,
                          "restored_lifecycle_id": old["lifecycle_id"]}
    return result, {"account_snapshot_id": account.get("account_snapshot_id"), "repaired": repaired, "skipped": skipped}


def _recovery_from_commit(root: Path, prior_commit: str, account: dict, *, apply: bool) -> dict:
    if not re.fullmatch(r"[a-f0-9]{40}", prior_commit):
        raise ValueError("recovery requires exact prior main commit SHA")
    subprocess.run(["git", "merge-base", "--is-ancestor", prior_commit, "HEAD"], cwd=root, check=True)
    def prior(path):
        return json.loads(subprocess.check_output(["git", "show", f"{prior_commit}:{path}"], cwd=root, text=True))
    state_path = root / STATE_PATH
    state = load(state_path)
    candidate, report = restore_verified_prior_peaks(
        root, prior_state=prior(STATE_PATH), prior_account=prior("data/state/account_fact.json"),
        current_state=state, account=account,
    )
    report.update({"prior_commit": prior_commit, "applied": apply})
    if apply and report["repaired"]:
        atomic_json_write(state_path, candidate)
    return report


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Refresh existing fixed-ratio state and optionally recover a verified same-batch prior peak")
    parser.add_argument("--restore-prior-commit", help="exact ancestor commit; read-only unless --apply-recovery")
    parser.add_argument("--apply-recovery", action="store_true")
    args = parser.parse_args()
    account = load(root / "data/state/account_fact.json")
    if args.apply_recovery and not args.restore_prior_commit:
        parser.error("--apply-recovery requires --restore-prior-commit")
    if args.restore_prior_commit:
        report = _recovery_from_commit(root, args.restore_prior_commit, account, apply=args.apply_recovery)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if not args.apply_recovery:
            return
    current = load(root / "data/state/CURRENT.json")
    snapshot_path = root / str(current.get("latest_snapshot") or "")
    snapshot = load(snapshot_path)
    if str(snapshot.get("quality_status") or "").upper() not in {"PASS", "DEGRADED"}:
        raise SystemExit("latest market snapshot is not usable")
    rows = {
        str(row.get("symbol") or "").strip(): row
        for row in (snapshot.get("rows") or [])
        if isinstance(row, dict)
    }
    fresh_max_age_seconds = int(load(root / "config/runtime_policy.json").get("fresh_max_age_seconds", 900))
    positions = []
    for original in account.get("positions") or []:
        position = dict(original)
        code = str(position.get("code") or "").strip()
        row = rows.get(code)
        position["fixed_ratio_quote"] = risk_quote_evidence(row, snapshot, fresh_max_age_seconds=fresh_max_age_seconds)
        if row and row.get("close") is not None:
            position["current_price"] = row["close"]
            position["last_price"] = row["close"]
            position["_market_snapshot_as_of"] = row.get("as_of_beijing") or ""
            position["_market_snapshot_quality"] = row.get("quality_status") or snapshot.get("quality_status") or ""
        positions.append(position)
    market_account = dict(account)
    market_account["positions"] = positions
    market_account["updated_at"] = str(snapshot.get("captured_at_beijing") or snapshot.get("captured_at") or account.get("updated_at") or "")
    market_account["source"] = "CANONICAL_MARKET_SNAPSHOT_FIXED_RATIO_REFRESH"
    market_account["_market_snapshot"] = {
        "path": str(current.get("latest_snapshot") or ""),
        "market_date": snapshot.get("market_date"),
        "node": snapshot.get("node"),
        "captured_at_beijing": snapshot.get("captured_at_beijing") or snapshot.get("captured_at") or "",
        "quality_status": snapshot.get("quality_status") or "",
        "row_count": len(rows),
    }
    refresh_fixed_ratio_metrics(root, market_account)


if __name__ == "__main__":
    main()
