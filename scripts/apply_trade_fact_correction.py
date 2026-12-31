from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from formal_file_mutation_gateway import upsert_formal_line
from process_state_sync_request import sync_experience_transaction_index
from confirmed_trade_facts import canonical_etf_fee_projection, trade_signature
try:
    from trade_event_temporal_semantics import normalize_trade_event_temporal_fields
except ModuleNotFoundError:
    from scripts.trade_event_temporal_semantics import normalize_trade_event_temporal_fields

ROOT = Path(os.environ.get("ETF_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()
STATE = ROOT / "data" / "state"
EQUITY = STATE / "etf_strategy_equity.json"
ARCHIVE = ROOT / "ETF市场行情档案_2026.md"
EXPERIENCE = ROOT / "ETF交易复盘与经验库_2026.md"
TZ = timezone(timedelta(hours=8))
ARCHIVE_START = "<!-- AUTO_TRADE_FACT_CORRECTIONS_START -->"
ARCHIVE_END = "<!-- AUTO_TRADE_FACT_CORRECTIONS_END -->"
EXPERIENCE_START = "<!-- AUTO_TRADE_FACT_CORRECTIONS_START -->"
EXPERIENCE_END = "<!-- AUTO_TRADE_FACT_CORRECTIONS_END -->"


def _apply_execution_metadata_correction(req: dict) -> int:
    """Repair only timestamps on an existing event; never touch account facts or economics."""
    event_id = str(req.get("trade_event_id") or "").strip()
    changes = req.get("changes")
    allowed = {"execution_date", "confirmation_date", "account_confirmed_at_beijing"}
    if not event_id or not isinstance(changes, dict) or not changes:
        raise RuntimeError("execution metadata correction requires trade_event_id and changes")
    unknown = set(changes) - allowed
    if unknown:
        raise RuntimeError("execution metadata correction contains forbidden fields: " + ",".join(sorted(unknown)))
    event_path = ROOT / "events" / "trades" / f"{event_id}.json"
    event = read_json(event_path, {}) or {}
    if not event:
        raise RuntimeError("existing trade event not found; correction cannot create a trade")
    if str(event.get("execution_status") or "").upper()=="SUPERSEDED":
        raise RuntimeError("retired representation cannot receive execution metadata or fee correction; reconcile the active components")
    before = dict(event)
    event.update(changes)
    normalize_trade_event_temporal_fields(event)
    economic = ("code", "side", "quantity", "price", "amount", "gross_amount", "net_cash_effect", "cash_flow_amount")
    for key in economic:
        if event.get(key) != before.get(key):
            raise RuntimeError(f"execution metadata correction changed economic field: {key}")
    if event == before:
        status = "RECONCILED"
    else:
        write_json(event_path, event)
        try:
            from build_execution_quality import build as build_execution_quality
        except ModuleNotFoundError:
            from scripts.build_execution_quality import build as build_execution_quality
        from state_manager import atomic_json_write
        atomic_json_write(STATE / "execution_quality.json", build_execution_quality(ROOT))
        status = "APPLIED"
    receipt = {
        "status": status,
        "correction_type": "EXECUTION_METADATA_CORRECTION",
        "trade_event_id": event_id,
        "changed_fields": sorted(k for k in changes if before.get(k) != event.get(k)),
        "account_fact_updated": False,
        "economic_fields_updated": False,
        "safety_boundary": "Only repairs execution/confirmation metadata on an existing trade event; account facts and economics remain untouched.",
    }
    write_json(STATE / "trade_fact_correction_receipt.json", receipt)
    print(json.dumps(receipt, ensure_ascii=False))
    return 0


def reconcile_account_cash_projection(event: dict, fee: float, request: dict, stamp: str) -> dict:
    """Annotate the observed account cash row without rewriting the observed balance chain.

    A broker statement can confirm the trade's net cash effect while the account
    snapshot still contains an older fee-derived cash delta. Preserve that
    observed chain, expose the canonical trade cash effect, and retain any
    residual as explicitly unreconciled evidence.
    """
    account = read_json(STATE / "account_fact.json", {}) or {}
    rows = account.get("account_change_events_after_confirmed_at") or []
    event_id = str(event.get("event_id") or "").strip()
    confirmed_at = str(event.get("confirmed_at_beijing") or "").strip()
    expected = net_cash_effect(event, fee)
    if not event_id or not confirmed_at or expected is None or not isinstance(rows, list):
        return {"status": "NOT_APPLICABLE", "reason": "missing_event_identity_or_cash_effect"}

    candidates = [
        row for row in rows
        if isinstance(row, dict)
        and str(row.get("object") or "").strip().lower() == "cash"
        and str(row.get("event_time") or "").strip() == confirmed_at
    ]
    if len(candidates) != 1:
        return {
            "status": "NOT_APPLIED",
            "reason": "cash_projection_match_not_unique",
            "candidate_count": len(candidates),
        }

    row = candidates[0]
    observed = safe_float(row.get("amount_delta"))
    row_changed = False
    annotations = {
        "reconciled_trade_event_id": event_id,
        "reconciled_trade_cash_effect": expected,
        "reconciled_trade_fee_amount": round(fee, 2),
        "reconciled_trade_fee_source": str(request.get("source") or "BROKER_SCREENSHOT_CONFIRMED"),
    }
    for key, value in annotations.items():
        if row.get(key) != value:
            row[key] = value
            row_changed = True
    if observed is not None:
        residual = round(observed - expected, 2)
        if row.get("unreconciled_delta") != residual:
            row["unreconciled_delta"] = residual
            row_changed = True
        status = "RECONCILED_BY_CONFIRMED_TRADE" if abs(residual) < 0.005 else "UNRECONCILED_ACCOUNT_CHANGE"
        if row.get("reconciliation_status") != status:
            row["reconciliation_status"] = status
            row_changed = True
        note = (
            f"成交事实净现金影响{expected:.2f}元；账户快照观察现金变化{observed:.2f}元；"
            f"残差{residual:.2f}元，保留原始账户余额链，不据此改写后续现金调整。"
        )
        if row.get("reconciliation_note") != note:
            row["reconciliation_note"] = note
            row_changed = True
    if row_changed:
        account["fee_fact_updated_at"] = stamp
        account["fee_fact_source"] = str(request.get("source") or "BROKER_SCREENSHOT_CONFIRMED")
        write_json(STATE / "account_fact.json", account)
    return {
        "status": "UPDATED" if row_changed else "ALREADY_ANNOTATED",
        "persisted": row_changed,
        "observed_delta": observed,
        "expected_delta": expected,
        "unreconciled_delta": round(observed - expected, 2) if observed is not None else None,
    }


def persist_statement_scope(request: dict, stamp: str) -> dict:
    """Persist the complete executed-transaction scope from the broker statement without inferring unexecuted orders."""
    scope = request.get("statement_scope")
    if not isinstance(scope, dict):
        return {"status": "NOT_APPLICABLE", "reason": "statement_scope_not_supplied"}
    account = read_json(STATE / "account_fact.json", {}) or {}
    prior = account.get("broker_statement_reconciliation")
    merged = dict(prior) if isinstance(prior, dict) else {}
    merged.update(scope)
    merged["updated_at_beijing"] = stamp
    changed = account.get("broker_statement_reconciliation") != merged
    if changed:
        account["broker_statement_reconciliation"] = merged
        write_json(STATE / "account_fact.json", account)
    return {
        "status": "UPDATED" if changed else "ALREADY_ANNOTATED",
        "persisted": changed,
        "statement_scope_status": merged.get("statement_scope_status"),
        "executed_transaction_scope_status": merged.get("executed_transaction_scope_status"),
        "unmatched_executed_transaction_entry_count": merged.get("unmatched_executed_transaction_entry_count"),
        "orders_and_cancellations_status": merged.get("orders_and_cancellations_status"),
        "round_trip_status": merged.get("round_trip_status"),
        "capital_release_status": merged.get("capital_release_status"),
    }


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def safe_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def net_cash_effect(event: dict, fee: float) -> float | None:
    """Derive the canonical cash movement from side, gross amount and fee."""
    gross = safe_float(event.get("amount"))
    if gross is None:
        gross = safe_float(event.get("gross_amount"))
    if gross is None:
        return None
    side = str(event.get("side") or event.get("action") or "").upper()
    if side == "SELL":
        return round(gross - fee, 2)
    if side == "BUY":
        return round(-(gross + fee), 2)
    return None


def equity_row_from_event(event: dict, fee: float) -> dict:
    """Project an already-recorded event when the auxiliary ledger lags it."""
    stamp = str(event.get("confirmed_at_beijing") or event.get("execution_at") or "")
    stamp = stamp.replace("T", " ")[:19]
    side = str(event.get("side") or event.get("action") or "").upper()
    gross = safe_float(event.get("amount"))
    row = {
        "datetime": stamp,
        "name": event.get("name"),
        "code": event.get("code"),
        "side": side,
        "quantity": event.get("quantity"),
        "price": event.get("price"),
        "gross_amount": gross,
        "source": f"events/trades/{event.get('event_id')}.json",
        "source_confidence": event.get("source_confidence") or event.get("source"),
        "entered_events_trades": True,
        "duplicate_check": f"unique_event_id_{event.get('event_id')}",
        "realized_pnl": None,
        "fee_amount": round(fee, 2),
        "fee_status": "CONFIRMED",
    }
    row["cash_flow_amount"] = net_cash_effect(event, fee)
    return row


def pending_fee_count(trades: list[dict], root: Path | None = None) -> int:
    if root is not None:
        return int(canonical_etf_fee_projection(root, trades)["pending_fee_count"])
    return sum(1 for t in trades if str(t.get("fee_status") or "").upper() != "CONFIRMED")


def rebuild_known_net(equity: dict, root: Path | None = None) -> None:
    trades = equity.get("trades") or []
    summary = equity.setdefault("summary", {})
    projection = canonical_etf_fee_projection(root, trades) if root is not None else None
    confirmed_fees = (
        projection["effective_confirmed_fee_sum"]
        if projection is not None
        else round(sum(float(t.get("fee_amount") or 0) for t in trades if str(t.get("fee_status") or "").upper() == "CONFIRMED"), 2)
    )
    gross_equity = safe_float(summary.get("current_gross_strategy_equity"))
    start_capital = safe_float(summary.get("starting_etf_strategy_capital")) or 200000.0
    gross_pnl = safe_float(summary.get("current_cumulative_pnl_gross"))
    if gross_equity is None:
        raise RuntimeError("etf_strategy_equity lacks gross basis required for deterministic fee correction")
    if gross_pnl is None:
        gross_pnl = round(gross_equity - start_capital, 2)
        summary["current_cumulative_pnl_gross"] = gross_pnl
    high_watermark = safe_float(summary.get("known_net_high_watermark")) or start_capital

    net_equity = round(gross_equity - confirmed_fees, 2)
    net_pnl = round(gross_pnl - confirmed_fees, 2)
    net_return_pct = round(net_pnl / start_capital * 100.0, 2)
    current_dd_amount = round(net_equity - high_watermark, 2)
    current_dd_pct = round(current_dd_amount / high_watermark * 100.0, 2) if high_watermark else None
    prior_max_dd = safe_float(summary.get("known_net_max_drawdown_amount"))
    prior_max_dd_pct = safe_float(summary.get("known_net_max_drawdown_pct"))
    prior_max_low = summary.get("known_net_max_drawdown_low")
    if prior_max_dd is None or current_dd_amount < prior_max_dd:
        max_dd_amount = current_dd_amount
        max_dd_pct = current_dd_pct
        max_low = datetime.now(TZ).date().isoformat()
    else:
        max_dd_amount = prior_max_dd
        max_dd_pct = prior_max_dd_pct
        max_low = prior_max_low

    pending = projection["pending_fee_count"] if projection is not None else pending_fee_count(trades)
    fee_summary = equity.setdefault("fee_summary", {})
    fee_summary["etf_confirmed_fees"] = confirmed_fees
    fee_summary["etf_pending_fees"] = pending
    fee_summary["pending_note"] = "canonical ETF fee projection"
    summary["confirmed_fees_separate"] = confirmed_fees
    summary["known_fees"] = confirmed_fees
    summary["pending_fee_count"] = pending
    summary["unknown_fee_flag"] = pending > 0
    summary["fee_status"] = "ALL_RECORDED_TRADE_FEES_CONFIRMED" if pending == 0 else f"{pending} RECORDED TRADE FEE(S) PENDING_OR_NOT_YET_DISPLAYED"
    summary["known_net_status"] = f"KNOWN_NET_DEDUCTS_{confirmed_fees:.2f}_CONFIRMED_ETF_FEES" + ("; NOT_FINAL_NET" if pending else "; RECORDED_FEES_COMPLETE")
    summary["known_net_current_strategy_equity"] = net_equity
    summary["known_net_current_cumulative_pnl"] = net_pnl
    summary["known_net_current_strategy_return_pct"] = net_return_pct
    summary["known_net_current_drawdown_amount"] = current_dd_amount
    summary["known_net_current_drawdown_pct"] = current_dd_pct
    summary["known_net_max_drawdown_amount"] = max_dd_amount
    summary["known_net_max_drawdown_pct"] = max_dd_pct
    summary["known_net_max_drawdown_low"] = max_low
    summary["known_net_equity_data_quality"] = "KNOWN_NET_COMPLETE_FOR_RECORDED_TRADE_FEES" if pending == 0 else "KNOWN_NET_PARTIAL_PENDING_RECORDED_TRADE_FEES"
    if projection is not None:
        summary["trade_count"] = projection["canonical_trade_count"]
        summary["known_net_status"] += "; CANONICAL_EVENT_OVERLAYS_INCLUDED"


def _apply_attribution_request(req: dict) -> int:
    required = ("request_id", "trade_event_id", "linked_decision_id", "provenance")
    missing = [k for k in required if not req.get(k)]
    if missing: raise RuntimeError("attribution correction missing required fields: " + ", ".join(missing))
    event_id, decision_id = str(req["trade_event_id"]).strip(), str(req["linked_decision_id"]).strip()
    event = read_json(ROOT / "events/trades" / f"{event_id}.json", {}) or {}
    if not re.fullmatch(r"[A-Za-z0-9_.+-]+", event_id) or not re.fullmatch(r"[A-Za-z0-9_.+:-]+", decision_id):
        raise RuntimeError("invalid canonical event/decision identity")
    if not re.fullmatch(r"[A-Za-z0-9_.+-]+", str(req["request_id"])):
        raise RuntimeError("invalid correction request identity")
    decision_path = ROOT / "events/decisions" / f"{decision_id}.json"
    decision = read_json(decision_path, {}) or {}
    if decision_id.startswith("FORMAL_COMPLETION:"):
        from decision_trade_link import explicit_formal_completion
        identity, decision, _ = explicit_formal_completion(ROOT, event, decision_id, strict=True)
        if identity != decision_id:
            raise RuntimeError("named formal completion failed explicit PIT/action validation")
        decision_path = ROOT / decision["attribution_source"]
    if not decision:
        # Formal Decision is canonically persisted as a formal review event
        # when the direct Scheduled Review completion path is used. Reuse that
        # frozen event for attribution; do not create a second decision object.
        for candidate in (ROOT / "events/reviews").glob("formal_*.json"):
            obj = read_json(candidate, {}) or {}
            if str(obj.get("decision_id") or "") == decision_id:
                decision = obj
                decision_path = candidate
                break
    if not event or not decision: raise RuntimeError("attribution correction source fact or Decision Fact is missing")
    from decision_trade_link import _effective_time, _time, _decision_mentions_trade
    dt, tt = _effective_time(decision), _time(event.get("executed_at_beijing") or event.get("executed_at") or event.get("confirmed_at_beijing"))
    if str(event.get("execution_status") or "EXECUTED").upper() != "EXECUTED" or not dt or not tt or dt >= tt:
        raise RuntimeError("attribution correction violates executed-trade/PIT contract")
    if not _decision_mentions_trade(decision, event): raise RuntimeError("attribution correction action/security semantics are incompatible")
    p = req["provenance"]
    if not isinstance(p, dict) or not all(str(p.get(k) or "").strip() for k in ("resolver","source_trade","source_decision","parent_request_id")):
        raise RuntimeError("attribution correction provenance is incomplete")
    expected_decision_source = str(decision_path.relative_to(ROOT)).replace("\\", "/")
    if p["source_trade"] != f"events/trades/{event_id}.json" or p["source_decision"] != expected_decision_source:
        raise RuntimeError("attribution correction provenance source mismatch")
    rd = ROOT / "requests/trade_fact_correction"; rd.mkdir(parents=True, exist_ok=True)
    existing = [read_json(x, {}) or {} for x in rd.glob("*.json") if str((read_json(x, {}) or {}).get("correction_type") or "").upper() == "DECISION_ATTRIBUTION" and str((read_json(x, {}) or {}).get("trade_event_id") or "") == event_id]
    ids = {str(x.get("linked_decision_id") or "") for x in existing}
    if ids - {decision_id}: raise RuntimeError("existing canonical attribution conflicts with requested Decision Fact")
    if decision_id.startswith("FORMAL_COMPLETION:") and str(event.get("linked_decision_id") or "") not in {"", decision_id}:
        raise RuntimeError("existing linked decision conflicts; explicit reconciliation required")
    req = dict(req); req.update({"correction_type":"DECISION_ATTRIBUTION","status":"APPLIED","immutable_trade_source":True})
    if existing and ids != {decision_id}:
        raise RuntimeError("trade already has a different canonical attribution correction")
    target=rd/f"{req['request_id']}.json"
    if not existing:
        if target.exists() and json.dumps(read_json(target,{}),ensure_ascii=False,sort_keys=True)!=json.dumps(req,ensure_ascii=False,sort_keys=True):
            raise RuntimeError("attribution correction request identity conflict")
        if not target.exists():
            write_json(target, req)
    # The raw ingress and execution economics remain immutable. A formal
    # completion correction also materializes the verified association on the
    # existing trade event: the account consistency contract reads this field.
    # Do not create a new execution or replay any account-sync request.
    changed = False
    if decision_id.startswith("FORMAL_COMPLETION:"):
        before = dict(event)
        event["linked_decision_id"] = decision_id
        event["execution_attribution"] = {
            "status": "READY", "decision_id": decision_id, "resolution": "EXPLICIT_FORMAL_COMPLETION_PIT_VALID",
        }
        from security_display_identity import corrected_objects, verify_account_name_only
        correction = corrected_objects(ROOT, event, req)
        name_info = None
        if correction:
            event, account_after, name_req = correction
            account_path = ROOT / "data/state/account_fact.json"
            account_before = read_json(account_path, {}) or {}
            verify_account_name_only(account_before, account_after, name_req, ROOT)
            if account_before != account_after:
                write_json(account_path, account_after)
            name_info = {"request_id": name_req["request_id"], "security_code": name_req["security_code"],
                         "canonical_name": name_req["canonical_name"]}
        changed = event != before
        if changed:
            write_json(ROOT / "events/trades" / f"{event_id}.json", event)
    else:
        name_info = None
    receipt_path = ROOT / "data/state/trade_fact_correction_receipt.json"
    receipt = {
        "status": "APPLIED" if changed or not existing else "RECONCILED",
        "correction_type": "DECISION_ATTRIBUTION",
        "request_id": req["request_id"], "trade_event_id": event_id,
        "linked_decision_id": decision_id, "provenance": p,
        "immutable_trade_source": True, "economic_fields_updated": False,
        "account_fact_updated": bool(name_info),
    }
    if name_info:
        receipt["display_name_correction"] = name_info
    prior = read_json(receipt_path, {}) or {}
    if not changed and all(prior.get(k) == v for k, v in receipt.items() if k != "status") and prior.get("status") in {"APPLIED", "RECONCILED"}:
        receipt = prior
    write_json(receipt_path, receipt)
    print(json.dumps(receipt, ensure_ascii=False))
    return 0


def attribution_readback(root: Path, request_path: str) -> dict:
    """Verify the precise correction and account mirror, with no writes."""
    path = (root / request_path).resolve()
    if not re.fullmatch(r"requests/trade_fact_correction/[A-Za-z0-9_.+-]+\.json", request_path) or path.parent != root / "requests/trade_fact_correction" or not path.is_file():
        raise RuntimeError("invalid canonical correction request path")
    req = read_json(path, {}) or {}
    event_id = str(req.get("trade_event_id") or "")
    decision_id = str(req.get("linked_decision_id") or "")
    if req.get("correction_type") != "DECISION_ATTRIBUTION" or not re.fullmatch(r"[A-Za-z0-9_.+-]+", event_id):
        raise RuntimeError("invalid attribution request")
    event = read_json(root / "events/trades" / f"{event_id}.json", {}) or {}
    receipt = read_json(root / "data/state/trade_fact_correction_receipt.json", {}) or {}
    if (receipt.get("status") not in {"APPLIED", "RECONCILED"} or receipt.get("request_id") != req.get("request_id")
        or receipt.get("trade_event_id") != event_id or receipt.get("linked_decision_id") != decision_id
        or receipt.get("provenance") != req.get("provenance")):
        raise RuntimeError("correction receipt does not identify the selected request")
    from decision_trade_link import resolve_link
    resolved, _, _ = resolve_link(root, event, decision_id)
    attr = event.get("execution_attribution") or {}
    if (event.get("linked_decision_id") != decision_id or resolved != decision_id
        or attr.get("status") != "READY" or attr.get("decision_id") != decision_id):
        raise RuntimeError("stored execution attribution not aligned")
    account = read_json(root / "data/state/account_fact.json", {}) or {}
    current = read_json(root / "data/state/CURRENT.json", {}) or {}
    keys = ("account_snapshot_id", "updated_at", "cash", "reserved_cash_for_settlement", "deployable_cash")
    mirror = current.get("account_fact") or {}
    if not account.get("account_snapshot_id") or any(account.get(k) != mirror.get(k) for k in keys):
        raise RuntimeError("CURRENT account batch or cash mismatch")
    if any(account.get(k) != current.get(k) for k in ("account_snapshot_id", "reserved_cash_for_settlement", "deployable_cash")):
        raise RuntimeError("CURRENT top-level account mirror mismatch")
    cash, reserved, usable = (safe_float(account.get(k)) for k in keys[-3:])
    if None in (cash, reserved, usable) or abs(max(0.0, cash - reserved) - usable) > 0.01:
        raise RuntimeError("canonical cash/deployable cash mismatch")
    quality = read_json(root / "data/state/execution_quality.json", {}) or {}
    rows = [x for x in quality.get("items", []) if x.get("trade_event_id") == event_id]
    if len(rows) != 1 or rows[0].get("decision_id") != decision_id or rows[0].get("raw_linked_decision_id") != decision_id:
        raise RuntimeError("execution-quality readback does not match the stored attribution")
    from sync_formal_files import render_same_day_formal_decision_index
    if str(current.get("market_date") or "") == str(event.get("execution_date") or ""):
        index = render_same_day_formal_decision_index(root, account)
        dashboard = (root / "ETF当前状态_DASHBOARD.md").read_text(encoding="utf-8")
        if index.strip() not in dashboard or not any(str(event.get("code")) in line and "归因已确认" in line for line in index.splitlines()):
            raise RuntimeError("Dashboard attribution projection does not match the current canonical index")
    from security_display_identity import verify_applied
    name_info = verify_applied(root, event, req)
    if name_info:
        if receipt.get("display_name_correction") != name_info:
            raise RuntimeError("display-name correction receipt mismatch")
        if rows[0].get("name") != name_info["canonical_name"]:
            raise RuntimeError("execution quality display name mismatch")
        marker = f"TRADE_EVENT:{event_id}"
        experience = (root / "ETF交易复盘与经验库_2026.md").read_text(encoding="utf-8")
        archive = (root / "ETF市场行情档案_2026.md").read_text(encoding="utf-8")
        projections = (
            [line for line in experience.splitlines() if marker in line],
            [line for line in archive.splitlines() if line.startswith(event_id + "｜")],
        )
        for matches in projections:
            if len(matches) != 1 or f'{name_info["canonical_name"]}（{name_info["security_code"]}）' not in matches[0]:
                raise RuntimeError("trade display-name projection mismatch")
        equity = read_json(root / "data/state/etf_strategy_equity.json", {}) or {}
        series = equity.get("series") or []
        valuation = series[-1] if series else {}
        position = (valuation.get("positions") or {}).get(name_info["security_code"]) or {}
        account_position = next(p for p in account["positions"] if p.get("code") == name_info["security_code"])
        if (equity.get("current_valuation_status") != "PASS"
                or valuation.get("date") != current.get("market_date")
                or valuation.get("date", "") < str(event.get("execution_date") or "")
                or position.get("quantity") != account_position.get("quantity")
                or abs(float(valuation.get("cash") or 0) + float(valuation.get("market_value") or 0)
                       - float(valuation.get("strategy_equity_gross") or 0)) > 0.01):
            raise RuntimeError("current ETF strategy valuation does not include the corrected fill")
    else:
        valuation = None
    def digest(value):
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"request_id": req["request_id"], "trade_event_id": event_id, "decision_id": decision_id,
            "account_batch": account["account_snapshot_id"], "account_sha256": digest(account),
            "current_account_sha256": digest(mirror), "execution_sha256": digest(event),
            "receipt_sha256": digest(receipt), "execution_quality_row_sha256": digest(rows[0]),
            **({"strategy_valuation_sha256": digest(valuation)} if name_info else {})}


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill newly confirmed metadata for an already-recorded trade without creating a new trade.")
    parser.add_argument("request_path")
    parser.add_argument("--verify-attribution", action="store_true")
    args = parser.parse_args()
    if args.verify_attribution:
        print(json.dumps(attribution_readback(ROOT, args.request_path), ensure_ascii=False, sort_keys=True))
        return 0
    request_path = (ROOT / args.request_path).resolve()
    if not args.request_path.strip() or ROOT not in request_path.parents or not request_path.is_file():
        raise RuntimeError("invalid correction request path")
    req = read_json(request_path, {}) or {}
    if req.get("event_type") == "TRADE_REPRESENTATION_CLOSURE":
        from trade_representation_overlap import apply
        result=apply(ROOT,req)
        print(json.dumps({"retired":result["retired_event_id"],"components":result["component_event_ids"]},ensure_ascii=False))
        return 0
    if req.get("event_type") == "HISTORICAL_CASE_ATTRIBUTION_CLOSURE":
        # One approved historical correction receipt, through the existing
        # fact owner. No account replay or live receipt slot overwrite.
        from historical_case_closure import apply
        print(json.dumps(apply(ROOT,req),ensure_ascii=False))
        return 0
    if str(req.get("correction_type") or "").upper() == "EXECUTION_METADATA_CORRECTION":
        return _apply_execution_metadata_correction(req)
    if str(req.get("correction_type") or "").upper() == "DECISION_ATTRIBUTION":
        return _apply_attribution_request(req)
    fee_only = req.get("fee_only", False)
    if not isinstance(fee_only, bool) or (fee_only and "statement_scope" in req):
        raise RuntimeError("fee_only must be boolean and cannot be combined with statement_scope")
    event_id = str(req.get("trade_event_id") or "").strip()
    fee = safe_float(req.get("fee_amount"))
    if not event_id or fee is None or fee < 0:
        raise RuntimeError("trade_event_id and non-negative fee_amount are required")

    event_path = ROOT / "events" / "trades" / f"{event_id}.json"
    event = read_json(event_path, {}) or {}
    if not event:
        raise RuntimeError("existing trade event not found; correction cannot create a trade")
    if str(event.get("execution_status") or "").upper()=="SUPERSEDED":
        raise RuntimeError("retired representation cannot receive execution metadata or fee correction; reconcile the active components")
    prior_fee = safe_float(event.get("fee_amount"))
    prior_status = str(event.get("fee_status") or "").upper()
    expected_net = net_cash_effect(event, fee)
    prior_net = safe_float(event.get("net_cash_effect") or event.get("cash_flow_amount"))
    fee_is_current = prior_status == "CONFIRMED" and prior_fee is not None and abs(prior_fee - fee) < 0.005
    net_cash_is_current = expected_net is None or (prior_net is not None and abs(prior_net - expected_net) < 0.005)
    already_confirmed_same = fee_is_current and net_cash_is_current
    if prior_status == "CONFIRMED" and prior_fee is not None and not fee_is_current:
        raise RuntimeError("existing confirmed fee differs; explicit correction conflict requires manual review")

    stamp = str(req.get("requested_at_beijing") or event.get("fee_confirmed_at_beijing") or datetime.now(TZ).isoformat(timespec="seconds"))
    equity = read_json(EQUITY, {}) or {}
    equity_before = json.dumps(equity, ensure_ascii=False, sort_keys=True)
    trades = equity.get("trades") or []
    source_ref = f"events/trades/{event_id}.json"
    # Recovery rows may predate the canonical event and therefore carry only
    # ``source=experience_trade_index``.  Match by the economic trade
    # signature as well, otherwise a fee correction updates the event/index
    # but leaves the auxiliary equity ledger permanently PENDING.
    event_signature = trade_signature(event)
    matches = [
        t for t in trades
        if (
            str(t.get("source") or "") == source_ref
            or str(t.get("duplicate_check") or "") == f"unique_event_id_{event_id}"
            or trade_signature(t) == event_signature
        )
    ]
    if fee_only:
        economic = trade_signature({**event, "event_id": None})
        matches = [t for t in trades if trade_signature({**t, "event_id": None}) == economic]
        if len(matches) != 1 or str(matches[0].get("event_id") or event_id) != event_id:
            raise RuntimeError("fee-only correction requires exactly one matching economic execution")
    elif len(matches) > 1:
        raise RuntimeError("strategy equity does not contain exactly one matching trade; refuse partial correction")
    if not already_confirmed_same:
        event["fee_amount"] = round(fee, 2)
        event["fee_status"] = "CONFIRMED"
        event["fee_confirmed_at_beijing"] = str(req.get("evidence_time_beijing") or stamp)
        event["fee_source"] = str(req.get("source") or "BROKER_SCREENSHOT_CONFIRMED")
        event["fact_updated_at_beijing"] = stamp
        if expected_net is not None:
            event["net_cash_effect"] = expected_net
            event["cash_flow_amount"] = expected_net
        write_json(event_path, event)

    if matches:
        row = matches[0]
        row["fee_amount"] = round(fee, 2)
        row["fee_status"] = "CONFIRMED"
        row["cash_flow_amount"] = net_cash_effect(event, fee)
    else:
        # The event is authoritative.  A lagging auxiliary reconstruction must
        # converge by adding exactly this event, never by creating a new event.
        equity.setdefault("trades", []).append(equity_row_from_event(event, fee))
        equity.setdefault("summary", {})["trade_count"] = len(equity["trades"])
    rebuild_known_net(equity, ROOT)
    equity_after = json.dumps(equity, ensure_ascii=False, sort_keys=True)
    if equity_after != equity_before:
        equity["generated_at"] = stamp
        write_json(EQUITY, equity)

    # Reconcile the canonical transaction index by the existing trade event.
    # This updates both marker-based rows and legacy rows that predate the
    # TRADE_EVENT marker; it never creates a second trade or CASE.
    if fee_only:
        sync_experience_transaction_index(event, fee_only=True)
        # Historical fee evidence names the execution, not an account cash row.
        # A shared screenshot timestamp can identify several trades at once.
        account_cash_projection = {"status": "NOT_APPLIED", "reason": "fee_only"}
        statement_scope_projection = {"status": "NOT_APPLICABLE", "reason": "fee_only"}
    else:
        sync_experience_transaction_index(event)
        account_cash_projection = reconcile_account_cash_projection(event, fee, req, stamp)
        statement_scope_projection = persist_statement_scope(req, stamp)

    target = f"{event.get('name') or ''}（{event.get('code') or ''}）"
    correction_key = f"FEE_{event_id}"
    date = str(event.get("execution_date") or event.get("confirmed_at_beijing") or "")[:10]
    fee_source = str(event.get("fee_source") or req.get("source") or "BROKER_SCREENSHOT_CONFIRMED")
    line = f"{date} 已有成交事实补充：{target}成交费用确认{fee:.2f}元；原成交数量、价格、方向和交易日不变；来源：{fee_source}。"
    upsert_formal_line(ROOT, ARCHIVE.name, ARCHIVE_START, ARCHIVE_END, correction_key, f"- {line}")
    upsert_formal_line(ROOT, EXPERIENCE.name, EXPERIENCE_START, EXPERIENCE_END, correction_key, f"- 事实补充｜{line} 不新增CASE、不改变历史交易判断。")
    summary = equity.get("summary") or {}
    receipt = {
        "status": "RECONCILED" if already_confirmed_same else "APPLIED",
        "trade_event_id": event_id,
        "security": target,
        "fee_amount": round(fee, 2),
        "trade_event_updated": not already_confirmed_same,
        "equity_updated": True,
        "dashboard_updated": True,
        "archive_updated": True,
        "experience_updated": True,
        "account_fact_updated": account_cash_projection.get("status") == "UPDATED" or statement_scope_projection.get("status") == "UPDATED",
        "account_cash_projection": account_cash_projection,
        "statement_scope_projection": statement_scope_projection,
        "master_updated": False,
        "pending_fee_count": pending_fee_count(trades, ROOT),
        "known_fees": summary.get("known_fees"),
        "known_net_current_strategy_return_pct": summary.get("known_net_current_strategy_return_pct"),
        "applied_at_beijing": stamp,
        "safety_boundary": "Only enriches an existing trade with user/broker-confirmed fee metadata; never creates a trade or changes quantity, price, side, execution date, MASTER, risk permission or trading action.",
    }
    receipt_path = STATE / "trade_fact_correction_receipt.json"
    if read_json(receipt_path, {}) != receipt:
        write_json(receipt_path, receipt)
    print(json.dumps(receipt, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


