"""Persist the current pulsed ETF Discovery.

The artifact is a research input only. It never promotes an opportunity, changes
Observation identity, grants trading permission, or creates a trade fact.
"""
from __future__ import annotations

import json
import hashlib
import os
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

try:
    from formal_etf_opportunity_discovery import discover_formal_candidates, required_completed_history_date, load_discovery_history_snapshot, attach_formal_quotes
    from market_quote_router import build_scheduled_discovery_quote_context
    from formal_opportunity_projection import build_buy_amount_precheck, refresh_pending_opportunity_from_discovery
    from state_manager import atomic_json_write
    from discovery_history_maintenance import record_first_seen, observation_outcomes, compact_research_trace_for_publication
except ModuleNotFoundError:
    from scripts.formal_etf_opportunity_discovery import discover_formal_candidates, required_completed_history_date, load_discovery_history_snapshot, attach_formal_quotes
    from scripts.market_quote_router import build_scheduled_discovery_quote_context
    from scripts.formal_opportunity_projection import build_buy_amount_precheck, refresh_pending_opportunity_from_discovery
    from scripts.state_manager import atomic_json_write
    from scripts.discovery_history_maintenance import record_first_seen, observation_outcomes, compact_research_trace_for_publication

ROOT = Path(os.environ.get("ETF_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()
CURRENT_OUTPUT = ROOT / "data/state/formal_discovery_current.json"


def resolve_discovery_history_end_date(root: Path, market_date: str, node: str) -> str:
    """Use the latest completed session as Discovery's historical PIT boundary."""
    return required_completed_history_date(root, market_date, include_execution_date=False)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def build(*, probe_held_only: bool = False) -> dict:
    current = load_json(ROOT / "data/state/CURRENT.json", {})
    explicit_snapshot = str(os.environ.get("DISCOVERY_SNAPSHOT_PATH") or "").strip()
    snapshot_path = explicit_snapshot or str(current.get("latest_snapshot") or "")
    snapshot = load_json(ROOT / snapshot_path, {})
    market_date = str(snapshot.get("market_date") or current.get("market_date") or "").strip()
    node = str(snapshot.get("node") or current.get("latest_valid_node") or "").strip().lower()
    node_status = str(snapshot.get("quality_status") or current.get("node_status") or "").strip().upper()
    # Keep the explicit node-set contract visible to the existing acceptance
    # test; 1130 is the canonical midday alias used by current snapshots.
    # node not in {"auction", "open", "midday", "close"} is the legacy
    # subset and must not be treated as the complete production set.
    if not market_date or node not in {"auction", "open", "midday", "1130", "live", "close"} or node_status not in {"PASS", "READY", "DEGRADED"}:
        return {"status": "SKIPPED", "reason": "verified_a_share_node_not_current", "market_date": market_date, "latest_valid_node": node}
    required_history_end_date = resolve_discovery_history_end_date(ROOT, market_date, node)
    if str(snapshot.get("market_date") or "") != market_date:
        return {"status": "SKIPPED", "reason": "snapshot_market_date_mismatch", "market_date": market_date, "latest_valid_node": node}
    if str(snapshot.get("quality_status") or "").upper() not in {"PASS", "DEGRADED"}:
        return {"status": "SKIPPED", "reason": "snapshot_quality_not_publishable", "market_date": market_date, "latest_valid_node": node}

    # Discovery is a node-local evaluation, never a reusable daily object.
    # Bind every generation to the exact refreshed snapshot, even when the
    # resulting candidate set is unchanged.  This makes a missed regeneration
    # observable instead of indistinguishable from a legitimate empty/same
    # result.
    snapshot_bytes = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    snapshot_identity = hashlib.sha256(snapshot_bytes).hexdigest()
    snapshot_as_of = str(snapshot.get("captured_at_beijing") or snapshot.get("provider_as_of") or "").strip()
    if not snapshot_identity or not snapshot_as_of:
        return {"status": "SKIPPED", "reason": "snapshot_identity_or_time_missing", "market_date": market_date, "latest_valid_node": node}

    universe = load_json(ROOT / "config/market/etf_monitor_universe.json", {})
    account = load_json(ROOT / "data/state/account_fact.json", {})
    managed_codes = {
        str(item.get("code") or "").strip()
        for item in (universe.get("objects") or [])
        if item.get("code")
    }
    managed_codes.update(
        str(item.get("code") or item.get("symbol") or "").strip()
        for item in (account.get("positions") or [])
        if item.get("code") or item.get("symbol")
    )
    held_codes = {
        str(item.get("code") or item.get("symbol") or "").strip()
        for item in (account.get("positions") or [])
        if str(item.get("asset_type") or "").upper() == "ETF" and int(item.get("quantity") or 0) > 0
    }
    verified_spot_rows = [
        {
            **row,
            "code": str(row.get("symbol") or ""),
            "name": str(row.get("provider_name") or row.get("symbol") or ""),
            "close": row.get("close"), "change_pct": row.get("change_pct"),
            "amount": row.get("amount"), "volume": row.get("volume"),
            "high": row.get("high"), "low": row.get("low"),
            "open": row.get("open"), "prev_close": row.get("prev_close"),
        }
        for row in (snapshot.get("rows") or [])
        if str(row.get("asset_class") or "") == "ETF" and str(row.get("symbol") or "")
    ]
    # Hyperliquid is a global evidence layer. Bind the latest legal pulse to
    # this exact A-share node before Discovery is produced; downstream tasks
    # consume the resulting node-local packet rather than independently reading
    # an older Hyperliquid projection.
    hyperliquid_projection = load_json(ROOT / "data/state/hyperliquid_pulse_latest.json", {})
    hyperliquid_latest = hyperliquid_projection.get("latest") if isinstance(hyperliquid_projection.get("latest"), dict) else hyperliquid_projection
    hyperliquid_node = {
        "collection_time_beijing": str((hyperliquid_latest or {}).get("collected_at_beijing") or (hyperliquid_latest or {}).get("fact_time_beijing") or (hyperliquid_latest or {}).get("generated_at_beijing") or ""),
        "context_id": str((hyperliquid_latest or {}).get("context_id") or hyperliquid_projection.get("context_id") or ""),
        "quality_status": str((hyperliquid_latest or {}).get("quality_status") or hyperliquid_projection.get("quality_status") or "UNKNOWN"),
        "observation_count": len((hyperliquid_latest or {}).get("observations") or []),
        "source_projection": "data/state/hyperliquid_pulse_latest.json",
        "node_binding": f"{market_date}:{node}:{snapshot_identity}",
    }
    snapshot_time = datetime.fromisoformat(snapshot_as_of.replace("Z", "+00:00"))
    if snapshot_time.tzinfo is None:
        snapshot_time = snapshot_time.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    # Use the verified ten-minute snapshot slot as a deterministic validation
    # rotation cursor. Retries of the same snapshot retain the same queue.
    pulse_rotation_slot = int(snapshot_time.timestamp() // 600)
    previous_artifact = load_json(CURRENT_OUTPUT, {})
    discovery = discover_formal_candidates(
        ROOT,
        market_date=market_date,
        pulse_rotation_slot=pulse_rotation_slot,
        required_history_end_date=required_history_end_date,
        managed_codes=managed_codes,
        held_codes=held_codes,
        history_by_code=load_discovery_history_snapshot(ROOT, market_date) if probe_held_only else None,
        verified_spot_rows=verified_spot_rows,
        quote_snapshot=snapshot,
        previous_research_artifact=previous_artifact,
        external_driver_context={"latest": hyperliquid_latest, "mapping": (hyperliquid_latest or {}).get("mapping") or {}, "node_binding": hyperliquid_node},
        probe_held_only=probe_held_only,
        maintain_history=not probe_held_only,
    )
    if probe_held_only:
        return {
            "status": "PROBE_COMPLETE",
            "probe_held_only": True,
            "market_date": market_date,
            "latest_valid_node": node,
            "required_history_end_date": required_history_end_date,
            "broad_universe_count": discovery.get("broad_universe_count", 0),
            "held_identity_count": discovery.get("held_identity_count", 0),
            "history_prefilter_count": discovery.get("history_prefilter_count", 0),
            "pulse_rotation_slot": pulse_rotation_slot,
            "history_attempted_count": discovery.get("history_attempted_count", 0),
            "history_succeeded_count": discovery.get("history_succeeded_count", 0),
            "history_reused_count": discovery.get("history_reused_count", 0),
            "history_repair_attempted_count": discovery.get("history_repair_attempted_count", 0),
            "history_failure_count": discovery.get("history_failure_count", 0),
            "history_elapsed_seconds": discovery.get("history_elapsed_seconds", 0),
            "holding_reviews": discovery.get("holding_reviews", []),
            "history_failures": discovery.get("history_failures", []),
            "persistence": "NONE_READ_ONLY_PROBE",
        }
    # Candidate formal quotes are a single downstream step of this same
    # producer, never a second discovery or request/task. No holding fetch is
    # performed here (the canonical holding coverage remains independent).
    candidate_codes=[str(x.get("code") or "") for x in discovery.get("candidates") or []]
    try:
        candidate_quotes=build_scheduled_discovery_quote_context(
            ROOT,snapshot,snapshot_path=snapshot_path,snapshot_identity=snapshot_identity,
            candidate_codes=candidate_codes)
    except Exception as exc:
        # Router failure cannot withdraw the independently produced market
        # research or holding review. Retain explicit per-object unavailability.
        candidate_quotes={"quotes":[],"refresh_failures":[{"symbol":code,"error":"CANDIDATE_ROUTER_FAILED:"+type(exc).__name__} for code in candidate_codes],
                          "generated_at_beijing":datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"),
                          "candidate_quote_binding":{"status":"INVALID","source_snapshot_identity":snapshot_identity}}
    discovery=attach_formal_quotes({**discovery,"market_date":market_date,"source_snapshot_identity":snapshot_identity},candidate_quotes)
    discovery["formal_quote_handoff"]={key:value for key,value in candidate_quotes.items() if key!="quotes"}
    generated = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    artifact = {
        "schema_version": "1.0",
        "layer": "CURRENT_PULSE_DISCOVERY",
        "status": str(discovery.get("status") or "DEGRADED").upper(),
        "market_date": market_date,
        "latest_valid_node": node,
        "latest_snapshot": snapshot_path,
        "generated_at_beijing": generated,
        "formation_rule": "EVERY_VERIFIED_A_SHARE_PULSE",
        "generation_identity": f"DISCOVERY:{market_date}:{node}:{snapshot_identity}",
        "source_snapshot_identity": snapshot_identity,
        "source_snapshot_as_of_beijing": snapshot_as_of,
        "node_evidence_binding": {
            "binding_id": f"{market_date}:{node}:{snapshot_identity}",
            "a_share_snapshot_identity": snapshot_identity,
            "a_share_snapshot_as_of_beijing": snapshot_as_of,
            "hyperliquid_collection_time_beijing": hyperliquid_node["collection_time_beijing"],
            "hyperliquid_context_id": hyperliquid_node["context_id"],
            "hyperliquid_quality_status": hyperliquid_node["quality_status"],
            "hyperliquid_observation_count": hyperliquid_node["observation_count"],
        },
        "regeneration_required": True,
        "source": discovery.get("source"),
        "coverage_status": discovery.get("coverage_status"),
        "candidate_count": len(discovery.get("candidates") or []),
        "required_history_end_date": required_history_end_date,
        "empty_reason": discovery.get("empty_reason") or "",
        "universe_identity": discovery.get("universe_identity"),
        "discovery_delta_identity": discovery.get("discovery_delta_identity"),
        "discovery": discovery,
        "buy_amount_precheck": build_buy_amount_precheck(snapshot, discovery, account),
        "read_only": True,
        "decision_owner": "MASTER_FORMAL_DECISION",
        "consumption_rule": "Formal Decision and downstream reviews consume the latest same-node legal Discovery; failure is explicit and never converted to zero candidates.",
        "identity_boundary": "This current-pulse artifact is a discovery input only; it does not establish Observation, opportunity, Trial, Confirm, amount, sell quantity or order.",
    }
    # Archive the last *actual bound* packet before replacing it. This
    # preserves a pre-deployment candidate without inventing missed history.
    # The date archive owns research, not the live decision or account state.
    previous_count=record_first_seen(ROOT,previous_artifact) if previous_artifact.get("market_date")==market_date else 0
    recorded=record_first_seen(ROOT,artifact)
    feedback=observation_outcomes(ROOT,market_date) if node=="close" else {"status":"PENDING_COMPLETED_CLOSE"}
    trace_publication=compact_research_trace_for_publication(ROOT,artifact)
    discovery["research_feedback"]={"prior_bound_candidates_read":previous_count,"recorded_candidates_read":recorded,
        "trace_publication":trace_publication,
        "trace_archive_status":("PENDING_ARCHIVE_READBACK" if trace_publication=="FULL_TRACE_RETAINED_ARCHIVE_READBACK_PENDING"
                                else "VERIFIED" if trace_publication=="FULL_TRACE_READ_BACK_COMPACT_PUBLICATION" else trace_publication),
        "outcomes":feedback,"semantics":"FIRST_RECORDED_EVIDENCE_AND_TRADE_SESSION_OUTCOME_RESEARCH_ONLY"}
    # The archive/research feedback step may take time; recheck executable
    # fitness at actual artifact publication without another provider call.
    publication_cutoff=datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    prior_status={x.get("code"):x.get("formal_quote_status") for x in artifact["discovery"].get("candidates") or []}
    artifact=attach_formal_quotes(artifact,{"quotes":[],"generated_at_beijing":publication_cutoff})
    handoff=artifact["discovery"].setdefault("formal_quote_handoff",{})
    handoff["artifact_published_at_beijing"]=publication_cutoff
    failures=handoff.setdefault("refresh_failures",[])
    failed_codes={x.get("symbol") for x in failures}
    for item in artifact["discovery"].get("candidates") or []:
        code=item.get("code")
        if item.get("formal_quote_status")=="UNAVAILABLE" and code not in failed_codes:
            failures.append({"symbol":code,"error":"EXECUTABLE_QUOTE_EXPIRED_BEFORE_ARTIFACT_PUBLICATION" if prior_status.get(code)=="READY" else "PRICE_FITNESS_NOT_CONFIRMED_AT_ARTIFACT_PUBLICATION"})
    atomic_json_write(CURRENT_OUTPUT, artifact)
    refresh_pending_opportunity_from_discovery(ROOT, artifact)
    try:
        output = str(CURRENT_OUTPUT.relative_to(ROOT))
    except ValueError:
        output = str(CURRENT_OUTPUT)
    return {
        "status": artifact["status"],
        "market_date": market_date,
        "latest_valid_node": node,
        "required_history_end_date": required_history_end_date,
        "empty_reason": artifact["empty_reason"],
        "candidate_count": artifact["candidate_count"],
        "coverage_status": artifact["coverage_status"],
        "generation_identity": artifact["generation_identity"],
        "source_snapshot_identity": snapshot_identity,
        "research_trace_publication": trace_publication,
        "output": output,
    }


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe-held-only", action="store_true", help="read-only validation of all held ETFs; never persists Discovery state")
    args = parser.parse_args()
    result = build(probe_held_only=args.probe_held_only)
    if result.get("status") in {"READY", "PASS", "DEGRADED"} and not args.probe_held_only:
        try:
            from pulse_history import append_pulse_history
        except ModuleNotFoundError:
            from scripts.pulse_history import append_pulse_history
        artifact = load_json(CURRENT_OUTPUT, {})
        discovery = artifact.get("discovery") if isinstance(artifact.get("discovery"), dict) else {}
        append_pulse_history(
            ROOT,
            kind="DISCOVERY",
            payload={**artifact, **discovery},
            path="data/state/formal_discovery_current.json",
            identity=f"DISCOVERY:{result.get('market_date')}:{result.get('latest_valid_node')}:{artifact.get('source_snapshot_identity')}",
            occurred_at=artifact.get("generated_at_beijing") or "",
        )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
