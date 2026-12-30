"""Shared read-only context projection. Never changes canonical evidence or trading authority."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

MARKET_FIELDS = {
    "market_regime_context": ("market_regime_context", "source_snapshot"),
    "market_structure_context": ("research_evidence.market_structure_context", "source_snapshot"),
    "intraday_path_features": ("intraday_path_features", "latest_snapshot"),
}

def _read(path):
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}

def _get(obj, path):
    for key in path.split("."):
        obj = obj.get(key) if isinstance(obj, dict) else None
    return obj if isinstance(obj, dict) else {}

def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

def same_current(context, current):
    mirror = context.get("current") or {}
    return bool(current.get("latest_snapshot") and current.get("market_date") and
                all(mirror.get(k) == current.get(k) for k in
                    ("latest_snapshot", "market_date", "latest_valid_node", "snapshot_commit", "account_snapshot_id", "account_snapshot_version", "account_fact_updated_at")))

def _matches(payload, current, snapshot_key):
    return bool(payload and current.get("latest_snapshot") and
                (payload.get("source_snapshot") if snapshot_key=="latest_snapshot" and payload.get("source_snapshot") else payload.get(snapshot_key)) == current.get("latest_snapshot") and
                payload.get("market_date") == current.get("market_date"))

def read_market_projection(root: Path, current: dict, name: str) -> dict:
    path, key = MARKET_FIELDS[name]
    standalone = _read(root / "data/state" / (name + ".json"))
    if _matches(standalone, current, key):
        return standalone
    # A legacy standalone artifact can lag the same-batch embedded canonical
    # producer. Never consume an older day's data as current, or a future node.
    context = _read(root / "data/state/decision_context.json")
    embedded = _get(context, path)
    if same_current(context, current) and _matches(embedded, current, key):
        return embedded
    return {"status": "MISSING_SAME_BATCH", "market_date": current.get("market_date"),
            "expected_snapshot": current.get("latest_snapshot"), "observed_snapshot": standalone.get(key),
            "read_only": True, "reason": "No matching current-market projection; historical facts are not current evidence."}

def read_phase4_projection(root: Path, current: dict, name: str) -> dict:
    raw = _read(root / "data/state" / (name + ".json"))
    if not current.get("latest_snapshot"):  # pre-snapshot/legacy fixtures
        return raw or {"status":"NOT_BUILT","read_only":True}
    if _matches(raw,current,"source_snapshot") and raw.get("account_snapshot_id")==current.get("account_snapshot_id") and raw.get("account_snapshot_version")==current.get("account_snapshot_version") and raw.get("account_fact_updated_at")==current.get("account_fact_updated_at"):
        return raw
    # A saved same-node decision packet already has the producer's actual
    # comparison/trigger projection. It is a read fallback, never a new trigger.
    context = _read(root / "data/state/decision_context.json")
    embedded = _get(context,name)
    if same_current(context,current) and embedded:
        return embedded
    return {"status":"MISSING_SAME_BATCH","ordered_candidates":[],"requires_formal_reassessment":False,
            "read_only":True,"expected_snapshot":current.get("latest_snapshot"),
            "reason":"Current comparison/trigger evidence unavailable; do not reuse an old node."}


def market_mirror_updates(root: Path, current: dict, decision: dict) -> dict:
    """Only recover already-produced exact same-batch evidence; do not rebuild prices."""
    if not same_current(decision, current):
        return {}
    updates = {}
    for name,(path,key) in MARKET_FIELDS.items():
        evidence = _get(decision, path)
        if _matches(evidence, current, key) and evidence != _read(root / "data/state" / (name + ".json")):
            updates[name] = evidence
    # On a legacy batch, Phase4's standalone files were not published.
    # Restore the existing read-only comparison and an unambiguous NO_NEW_TRIGGER
    # only. Do not re-run triggering from historical requests or invent action.
    binding={"market_date":current.get("market_date"),"source_snapshot":current.get("latest_snapshot"),
             **{k:current.get(k) for k in ("account_snapshot_id","account_snapshot_version","account_fact_updated_at")}}
    for name in ("capital_efficiency_ranking","decision_trigger"):
        raw=_read(root / "data/state" / (name+".json"))
        if all(raw.get(k)==v for k,v in binding.items()):
            continue
        visible=_get(decision,name)
        if name=="capital_efficiency_ranking":
            legal=visible.get("read_only") is True and visible.get("as_of")==current.get("captured_at") and isinstance(visible.get("comparison_universe"),list)
        else:
            legal=(visible.get("read_only") is True and visible.get("status")=="NO_NEW_TRIGGER" and
                   visible.get("request_bound") is False and not visible.get("request_id") and
                   visible.get("requires_formal_reassessment") is False and not visible.get("pending_trigger"))
        if legal:
            updates[name]={**visible,**binding,"publication_recovery":"EXACT_SAME_NODE_READ_PROJECTION"}
    return updates

def compact_discovery(discovery: dict) -> dict:
    """Keep every candidate, holding and quote; avoid copying verified archive research traces."""
    if not isinstance(discovery, dict):
        return discovery
    nested = discovery.get("discovery")
    source = nested if isinstance(nested, dict) else discovery
    scan = source.get("research_scan")
    trace = source.get("research_trace")
    if not isinstance(scan, dict) or not isinstance(trace, dict):
        return discovery
    # Only a producer-verified archive is eligible. Retain non-verified full
    # traces and legacy packets unchanged.
    if (trace.get("detail_scope") != "VERIFIED_DAILY_ARCHIVE_FULL_TRACE"
            or not trace.get("archive_path") or not trace.get("archive_node_identity")
            or trace.get("archive_node_identity") != discovery.get("source_snapshot_identity")):
        return discovery
    compact = dict(source)
    removed = {}
    if isinstance(trace.get("objects"), list):
        removed["research_trace.objects"] = {"count": len(trace["objects"]), "sha256": _digest(trace["objects"])}
        compact["research_trace"] = {k:v for k,v in trace.items() if k != "objects"}
        compact["research_trace"]["object_count"] = len(trace["objects"])
    if isinstance(scan.get("priority_order"), list):
        removed["research_scan.priority_order"] = {"count": len(scan["priority_order"]), "sha256": _digest(scan["priority_order"])}
        compact["research_scan"] = {k:v for k,v in scan.items() if k != "priority_order"}
    if not removed:
        return discovery
    compact["research_detail_scope"] = "CANONICAL_SAME_NODE_DISCOVERY_AND_DAILY_RESEARCH_ARCHIVE"
    compact["research_detail_reference"] = {
        "source_path": "data/state/formal_discovery_current.json",
        "snapshot": discovery.get("latest_snapshot"),
        "generation_identity": discovery.get("generation_identity"),
        "source_snapshot_identity": discovery.get("source_snapshot_identity"),
        "archive_path": trace["archive_path"], "archive_node_identity": trace["archive_node_identity"],
        "omitted_duplicate_fields": removed,
    }
    return {**discovery,"discovery":compact} if isinstance(nested,dict) else compact

def pulse_latest_reference(latest, field):
    if not isinstance(latest, dict) or not latest:
        return latest
    return {k:latest[k] for k in ("identity","context_id","kind","formed_at_beijing","fact_time_beijing",
            "status","quality_status","coverage_status","candidate_count","observation_count","latest_snapshot",
            "source_snapshot_identity","source_snapshot_as_of_beijing") if k in latest} | {
            "detail_ref": field, "detail_sha256": _digest(latest)}

def compact_pulse_duplicates(context: dict) -> dict:
    """Full same-day sequence lives once in its index. Other views refer to it."""
    result = dict(context)
    continuous = context.get("continuous_pulse_consumption")
    if isinstance(continuous, dict):
        result["continuous_pulse_consumption"] = compact = dict(continuous)
        for kind in ("discovery", "hyperliquid"):
            field = f"{kind}_latest"
            index = context.get(f"{kind}_pulse_index") or {}
            latest = index.get("latest")
            if latest and continuous.get(field) == latest:
                compact[field] = pulse_latest_reference(latest, f"{kind}_pulse_index.latest")
    contribution = context.get("hyperliquid_contribution")
    if isinstance(contribution,dict):
        sequence = (context.get("hyperliquid_pulse_index") or {}).get("pulse_sequence")
        if sequence and contribution.get("pulse_sequence") == sequence:
            result["hyperliquid_contribution"] = {k:v for k,v in contribution.items() if k!="pulse_sequence"}
            result["hyperliquid_contribution"]["pulse_sequence_ref"] = {
                "path": "hyperliquid_pulse_index.pulse_sequence", "count": len(sequence), "sha256": _digest(sequence)}
    return result

def compact_decision(context):
    if not isinstance(context.get("formal_etf_discovery"),dict):
        return context
    return {**context,"formal_etf_discovery":compact_discovery(context["formal_etf_discovery"])}

def compact_review(context):
    result = compact_pulse_duplicates(context)
    if isinstance(context.get("formal_discovery"),dict):
        result["formal_discovery"] = compact_discovery(context["formal_discovery"])
    return result

def read_projection_drift(root, current):
    decision = _read(root / "data/state/decision_context.json")
    review = _read(root / "data/state/review_context.json")
    relative=_read(root/"data/state/relative_strength.json")
    delta=_read(root/"data/state/research_evidence_delta.json")
    evidence=decision.get("research_evidence") or {}
    snapshot=_read(root/current["latest_snapshot"]) if current.get("latest_snapshot") else {}
    # No new data may be generated where the source itself is unavailable.
    relative_drift=bool(snapshot.get("market_date")==current.get("market_date") and snapshot.get("quality_status") in {"PASS","DEGRADED"} and
                        (not _matches(relative,current,"source_snapshot") or not _matches(delta,current,"source_snapshot")
                         or evidence.get("source_snapshot")!=current.get("latest_snapshot")))
    return bool(same_current(decision,current) and
                (relative_drift or market_mirror_updates(root,current,decision) or compact_decision(decision)!=decision or
                 (same_current(review,current) and compact_review(review)!=review)))

def validate_context_references(root: Path, current: dict) -> list[str]:
    """Verify compact references, even after a retry no longer needs compaction."""
    issues=[]
    canonical=_read(root/"data/state/formal_discovery_current.json")
    for kind,field in (("decision_context","formal_etf_discovery"),("review_context","formal_discovery")):
        context=_read(root/"data/state"/(kind+".json"))
        if not same_current(context,current):
            continue
        artifact=context.get(field) or {}
        nested=artifact.get("discovery") or artifact
        reference=nested.get("research_detail_reference") or {}
        if reference and (kind=="decision_context" or current.get("latest_valid_node") in {"1130","close","1500"}):
            same=(reference.get("source_snapshot_identity")==canonical.get("source_snapshot_identity") and
                  reference.get("generation_identity")==canonical.get("generation_identity") and
                  reference.get("snapshot")==canonical.get("latest_snapshot"))
            # Do not compare an earlier, coherent review to a later producer.
            # An exact current batch must have a matching canonical identity.
            if not same:
                issues.append(kind+": Discovery reference identity mismatch")
            else:
                inner=canonical.get("discovery") or canonical
                for path,digest in (reference.get("omitted_duplicate_fields") or {}).items():
                    keys=path.split(".")
                    value=inner
                    for k in keys:value=value.get(k) if isinstance(value,dict) else None
                    if not isinstance(value,list) or len(value)!=digest.get("count") or _digest(value)!=digest.get("sha256"):
                        issues.append(kind+": Discovery reference content mismatch "+path)
        continuous=context.get("continuous_pulse_consumption") or {}
        for pulse in ("discovery","hyperliquid"):
            ref=continuous.get(pulse+"_latest") or {}
            if ref.get("detail_ref"):
                latest=(context.get(pulse+"_pulse_index") or {}).get("latest")
                if ref["detail_ref"]!=pulse+"_pulse_index.latest" or ref.get("detail_sha256")!=_digest(latest):
                    issues.append(kind+": pulse latest content mismatch "+pulse)
        ref=(context.get("hyperliquid_contribution") or {}).get("pulse_sequence_ref") or {}
        if ref:
            seq=(context.get("hyperliquid_pulse_index") or {}).get("pulse_sequence")
            if not isinstance(seq,list) or ref.get("path")!="hyperliquid_pulse_index.pulse_sequence" or ref.get("sha256")!=_digest(seq) or ref.get("count")!=len(seq):
                issues.append(kind+": Hyperliquid sequence content mismatch")
    return issues
