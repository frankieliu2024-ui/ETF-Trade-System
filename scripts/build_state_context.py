from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from build_intraday_path_features import build as build_intraday_path_features
from build_minute_path_features import build as build_minute_path_features
from build_market_regime_context import build as build_market_regime_context
from build_market_structure_context import build as build_market_structure_context
from build_research_features import build as build_research_features, build_daily_features, build_relative_strength
from build_research_evidence_delta import build as build_research_evidence_delta
from build_execution_quality import build as build_execution_quality
from build_skfolio_risk_evidence import build as build_skfolio_risk_evidence
from build_etf_share_flow_evidence import build as build_etf_share_flow_evidence
from build_margin_financing_evidence import build as build_margin_financing_evidence
from build_low_cost_alpha_evidence import build as build_low_cost_alpha_evidence
from build_active_return_evidence import build as build_active_return_evidence
from build_research_execution_bridge import build as build_research_execution_bridge
from build_phase4_automation import build as build_phase4_automation
from build_stock_context import build_managed_position_projection, validate_managed_position_market_alignment
from state_manager import atomic_json_write, build_dashboard_candidate, build_decision_context, build_decision_trace, build_research_evidence_summary, now_utc, read_current
from sync_formal_files import sync_dashboard_projection
from fixed_ratio_position_metrics import refresh_fixed_ratio_metrics, position_risk_quote
from market_quote_router import _snapshot_sha
from formal_etf_opportunity_discovery import attach_formal_quotes
from formal_opportunity_projection import build_formal_fact_display
from zoneinfo import ZoneInfo
from context_read_projection import compact_decision, market_mirror_updates, same_current


ROOT = Path(os.environ.get("ETF_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()


def compact_skfolio_risk(evidence: dict) -> dict:
    account = evidence.get("current_account") or {}
    release = [
        {
            "display_name": x.get("display_name"),
            "risk_side_release_efficiency": x.get("risk_side_release_efficiency"),
            "account_etf_weight": x.get("account_etf_weight"),
        }
        for x in (account.get("risk_side_release_efficiency") or [])
    ]
    return {
        "status": evidence.get("status"),
        "mode": evidence.get("mode"),
        "risk_data_end": evidence.get("risk_data_end"),
        "data_alignment": evidence.get("data_alignment"),
        "decision_block_reason": evidence.get("decision_block_reason"),
        "use_in_current_decision": evidence.get("use_in_current_decision", False),
        "current_account_high_corr_components": account.get("high_corr_components") or [],
        "risk_side_release_efficiency": release,
        "interpretation_rule": evidence.get("interpretation_rule"),
        "decision_eligible": False,
        "use_as_decision_evidence": evidence.get("use_in_current_decision", False),
        "can_generate_decision_independently": False,
        "trade_signal": None,
        "portfolio_target": None,
    }


def compact_share_flow(evidence: dict) -> dict:
    usable = bool(evidence.get("use_in_current_decision", False))
    if not usable:
        return {
            "status": evidence.get("status"),
            "mode": evidence.get("mode"),
            "use_in_current_decision": False,
            "price_as_of_market_date": evidence.get("price_as_of_market_date"),
            "share_fact_latest_date": evidence.get("share_fact_latest_date"),
            "degraded_reason": evidence.get("degraded_reason") or evidence.get("error") or evidence.get("status_reason"),
            "interpretation_rule": "当前证据不可用于决策时只保留状态和原因，不把空排名或旧值塞入正式决策上下文。",
            "decision_eligible": False,
            "trade_signal": None,
            "trial_confirm": None,
            "portfolio_target": None,
        }
    ranking = [
        {
            "display_name": x.get("display_name"),
            "rank": x.get("conditional_increment_rank"),
            "rank_value": x.get("conditional_increment_rank_value"),
        }
        for x in (evidence.get("items") or [])
    ]
    return {
        "status": evidence.get("status"),
        "mode": evidence.get("mode"),
        "use_in_current_decision": True,
        "price_as_of_market_date": evidence.get("price_as_of_market_date"),
        "share_fact_latest_date": evidence.get("share_fact_latest_date"),
        "coverage": evidence.get("coverage"),
        "conditional_increment_ranking": ranking,
        "interpretation_rule": evidence.get("interpretation_rule"),
        "decision_eligible": False,
        "use_as_decision_evidence": evidence.get("use_in_current_decision", False),
        "can_generate_decision_independently": False,
        "trade_signal": None,
        "trial_confirm": None,
        "portfolio_target": None,
    }


def compact_margin_financing(evidence: dict) -> dict:
    return {
        "status": evidence.get("status"),
        "mode": evidence.get("mode"),
        "use_in_current_decision": evidence.get("use_in_current_decision", False),
        "fact_latest_date": evidence.get("fact_latest_date"),
        "provider": evidence.get("provider"),
        "primary_evidence": evidence.get("primary_evidence") or {},
        "secondary_evidence": evidence.get("secondary_evidence") or {},
        "applies_to": evidence.get("applies_to") or [],
        "validated_reference": evidence.get("validated_reference") or {},
        "interpretation_rule": evidence.get("interpretation_rule"),
        "decision_eligible": False,
        "use_as_decision_evidence": evidence.get("use_in_current_decision", False),
        "can_generate_decision_independently": False,
        "trade_signal": None,
        "trial_confirm": None,
        "portfolio_target": None,
    }


def load_json(path: Path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return fallback


def build_holding_risk_reviews(root: Path, projection: dict) -> list[dict]:
    """Publish deterministic, read-only fixed-ratio facts for formal decisions."""
    positions = [p for p in (projection.get("positions") or []) if isinstance(p, dict)]
    account = {"positions": positions, "trades": [], "updated_at": projection.get("account_updated_at")}
    records = refresh_fixed_ratio_metrics(root, account)
    reviews = []
    for position in positions:
        code = str(position.get("code") or "").strip()
        if not code:
            continue
        record = records.get(code) if isinstance(records.get(code), dict) else {}
        cost = 0.0
        try:
            cost = float(position.get("cost") or 0)
            current = float(position.get("current_price") or 0)
            current_pct = (current - cost) / cost * 100 if cost > 0 and current else None
        except (TypeError, ValueError, ZeroDivisionError):
            current_pct = None
        try:
            highest = float(record.get("high_water_return_pct"))
        except (TypeError, ValueError):
            highest = None
        quote = position_risk_quote(position, record)
        reference_pct = current_pct
        if quote.get("eligible") is not True:
            current_pct = None
        # An initialized baseline is not evidence of an observed peak.
        if not record.get("coverage_as_of") and not record.get("high_water_at"):
            highest = None
        if record.get("baseline_cost") not in (None, "") and cost > 0 and abs(float(record["baseline_cost"]) - cost) > 1e-9:
            highest = None  # Cost basis drift requires factual revaluation, not mixed units.
        drawdown = highest - current_pct if highest is not None and current_pct is not None else None
        threshold = 5.0 if highest is not None and highest >= 15.0 else 3.0 if highest is not None and highest >= 5.0 else None
        stop_loss = current_pct <= -5.0 if current_pct is not None else None
        take_profit = None if drawdown is None else bool(threshold is not None and drawdown >= threshold)
        trigger = True if stop_loss is True or take_profit is True else (None if stop_loss is None or take_profit is None else False)
        reviews.append({
            "code": code, "name": position.get("name") or code,
            "current_price": position.get("current_price"), "cost": position.get("cost"),
            "current_return_pct": current_pct, "highest_return_pct": highest,
            "drawdown_pct": drawdown, "applicable_drawdown_threshold_pct": threshold,
            "stop_loss_triggered": stop_loss, "take_profit_triggered": take_profit,
            "fixed_ratio_triggered": trigger,
            "forced_management_action": "全部退出" if trigger is True else "无法确认" if trigger is None else "未触发",
            "quote_as_of_beijing": position.get("market_as_of_beijing") or "",
            "quote_quality": position.get("market_quality_status") or "",
            "risk_quote_eligible": quote.get("eligible") is True,
            "risk_quote_reason": quote.get("reason"),
            "risk_effective_as_of_beijing": quote.get("effective_as_of"),
            "reference_return_pct": reference_pct,
            "source": "account_fact.positions+CURRENT.latest_snapshot+fixed_ratio_position_metrics",
        })
    return reviews


def update_holding_risk_projection(root: Path, context: dict) -> None:
    """Bind the two holding-risk views to the same latest account/quote batch."""
    managed_projection = build_managed_position_projection(root)
    if managed_projection.get("market_snapshot") and str(managed_projection.get("market_snapshot_quality_status") or "").upper() in {"PASS", "DEGRADED"}:
        missing_quotes = validate_managed_position_market_alignment(managed_projection)
        managed_projection["market_quote_alignment"] = {
            "status": "PASS" if not missing_quotes else "PARTIAL",
            "missing_etf_quotes": missing_quotes,
            "decision_boundary": "仅限制受影响持仓的当前行情、收益和动作置信度；不得阻断核心市场快照合法时的FINAL_CONTENT、completion或通知主链。",
        }
    context["managed_position_sell_review"] = managed_projection
    context["holding_risk_reviews"] = build_holding_risk_reviews(root, managed_projection)
    context["holding_risk_review_contract"] = {
        "read_only": True,
        "purpose": "为正式决策提供逐持仓固定比例止盈止损的确定性事实，不自动下单、不阻断正文。",
        "missing_fact_policy": "仅限制受影响对象的判断置信度，不将缺失改写为未触发。",
    }
    context["formal_fact_display"] = build_formal_fact_display(context)

def compact_contribution_audit(audit: dict) -> dict:
    try:
        from research_decision_outcome import learning_source_identity
    except ModuleNotFoundError:
        from scripts.research_decision_outcome import learning_source_identity
    learning=audit.get("decision_learning") or {}
    return {
        "status": audit.get("status"),
        "mode": audit.get("mode"),
        "rule": audit.get("rule"),
        "decision_attribution": audit.get("decision_attribution") or {},
        "trade_attribution": audit.get("trade_attribution") or {},
        "evidence_use_counts": audit.get("evidence_use_counts") or {},
        "recent_trades": audit.get("recent_trades") or [],
        "redundancy_review": audit.get("redundancy_review") or {},
        "learning_market_date": audit.get("market_date"),
        "learning_close_snapshot": audit.get("close_snapshot"),
        "learning_source_identity": learning_source_identity(audit),
        "object_learning": {"source_counts":learning.get("source_counts",{}),
                            "outcome_cohorts":learning.get("outcome_cohorts",{}),
                            "missed_upside_review_examples":(learning.get("missed_upside_review_examples") or [])[:5],
                            "boundary":"探索性后验证据，不是交易授权；与本次实时判断分离。"},
    }


def refresh_published_learning_summary(root: Path) -> dict:
    """Existing decision-context writer: consume the latest *published* close
    learning, without rebuilding quotes, Discovery, or historical decisions.
    """
    current=read_current(root)
    path=root/"data/state/decision_context.json"
    context=load_json(path,{})
    audit=load_json(root/"data/state/research_contribution_audit.json",{})
    feedback=load_json(root/"data/state/research_master_candidates.json",{})
    mirror=context.get("current") or {}
    snapshot=current.get("latest_snapshot")
    if not snapshot or audit.get("status")!="READY" or audit.get("close_snapshot")!=snapshot or audit.get("market_date")!=current.get("market_date"):
        return {"status":"NOT_CURRENT_CLOSE","changed":False}
    if any(str(mirror.get(k) or "")!=str(current.get(k) or "") for k in ("latest_snapshot","market_date","account_snapshot_id","account_snapshot_version","account_fact_updated_at")):
        return {"status":"DECISION_CONTEXT_BATCH_MISMATCH","changed":False}
    summary=compact_contribution_audit(audit)
    if (feedback.get("current_inventory") or {}).get("canonical_current_outcome_count")!=(audit.get("decision_learning") or {}).get("outcome_file_count"):
        return {"status":"FEEDBACK_INVENTORY_MISMATCH","changed":False}
    old=(context.get("research_evidence") or {}).get("research_contribution_audit")
    changed=old!=summary or context.get("research_master_candidates")!=feedback
    case_digest=audit.get("historical_case_closure_sha256")
    if case_digest:
        quality=load_json(root/"data/state/execution_quality.json",{})
        if quality.get("historical_case_closure_sha256")!=case_digest:
            return {"status":"HISTORICAL_EXECUTION_QUALITY_HANDOFF_MISMATCH","changed":False}
        if context.get("execution_quality")!=quality:
            context["execution_quality"]=quality
            changed=True
    if changed:
        context.setdefault("research_evidence",{})["research_contribution_audit"]=summary
        context["research_master_candidates"]=feedback
        atomic_json_write(path,context)
    return {"status":"READY","changed":changed,"snapshot":snapshot,"learning_source_identity":summary["learning_source_identity"],
            "decision_count":summary["decision_attribution"].get("total_decisions")}



def _minute_item_usable(item: dict | None) -> bool:
    return bool(
        item
        and item.get("status") == "READY"
        and item.get("item_quality_pass") is True
        and item.get("freshness_pass") is True
        and (item.get("sampling") or {}).get("continuity_pass") is True
        and (item.get("quote_alignment") or {}).get("pass") is True
        and (item.get("point_in_time") or {}).get("pass") is True
    )


def select_intraday_path_features(root: Path) -> tuple[dict, dict]:
    discrete = build_intraday_path_features(root)
    minute = None
    minute_error = None
    try:
        minute = build_minute_path_features(root)
    except Exception as exc:
        minute_error = str(exc)[-1000:]

    quality = (minute or {}).get("quality_summary") or {}
    minute_by_symbol = {str(x.get("symbol")): x for x in ((minute or {}).get("features") or []) if x.get("symbol")}
    merged = []
    minute_symbols = []
    fallback_symbols = []
    fallback_reasons = {}
    native_discrete_symbols = []

    for discrete_item in (discrete.get("features") or []):
        symbol = str(discrete_item.get("symbol") or "")
        if str(discrete_item.get("asset_class") or "").upper() != "ETF":
            merged.append({
                **discrete_item,
                "production_source": "DISCRETE_SNAPSHOT_PATH",
                "path_role": "PRODUCTION_NATIVE_DISCRETE_EVIDENCE",
            })
            native_discrete_symbols.append(symbol)
            continue

        minute_item = minute_by_symbol.get(symbol)
        if _minute_item_usable(minute_item):
            merged.append({
                **minute_item,
                "production_source": "TENCENT_1M",
                "path_role": "PRODUCTION_STRUCTURE_EVIDENCE",
            })
            minute_symbols.append(symbol)
        else:
            reason = "minute_missing"
            if minute_item:
                reason = minute_item.get("error") or "minute_item_quality_gate_failed"
            merged.append({
                **discrete_item,
                "production_source": "DISCRETE_SNAPSHOT_PATH",
                "path_role": "PRODUCTION_STRUCTURE_EVIDENCE_FALLBACK",
                "fallback_reason": reason,
            })
            fallback_symbols.append(symbol)
            fallback_reasons[symbol] = reason

    etf_total = len(minute_symbols) + len(fallback_symbols)
    if etf_total and len(minute_symbols) == etf_total:
        selected_source = "TENCENT_1M"
        mode = "TENCENT_1M_ETF_PATH_PRODUCTION_EVIDENCE"
    elif minute_symbols:
        selected_source = "HYBRID_OBJECT_LEVEL"
        mode = "HYBRID_TENCENT_1M_WITH_DISCRETE_OBJECT_FALLBACK"
    else:
        selected_source = "DISCRETE_SNAPSHOT_PATH"
        mode = discrete.get("mode") or "DISCRETE_SNAPSHOT_PATH"

    selected = {
        **discrete,
        "schema_version": "1.2",
        "mode": mode,
        "status": "READY" if merged else discrete.get("status"),
        "features": merged,
        "production_selection": {
            "selected_source": selected_source,
            "preferred_source": "TENCENT_1M",
            "fallback_source": "DISCRETE_SNAPSHOT_PATH",
            "selection_mode": "PER_ETF_OBJECT",
            "minute_selected_count": len(minute_symbols),
            "fallback_count": len(fallback_symbols),
            "native_discrete_count": len(native_discrete_symbols),
            "minute_selected_symbols": minute_symbols,
            "fallback_symbols": fallback_symbols,
            "native_discrete_symbols": native_discrete_symbols,
            "fallback_reasons": fallback_reasons,
            "formal_latest_price_source_unchanged": True,
            "decision_boundary": "腾讯分钟源只参与ETF日内结构；ETF单对象失败只回退该ETF。指数等非ETF对象继续使用其原生离散路径，不计入ETF fallback。正式最新价继续由quote router决定。",
        },
        "minute_validation_evidence": {
            "status": (minute or {}).get("status") if minute else "ERROR",
            "coverage_ratio": (minute or {}).get("coverage_ratio") if minute else None,
            "formal_gate_pass": quality.get("formal_gate_pass"),
            "production_usable_ratio": quality.get("production_usable_ratio"),
            "quality_summary": quality,
            "error": minute_error,
            "role": "VALIDATION_PROVENANCE_ONLY_NOT_PRODUCTION_PERMISSION",
        },
    }
    diagnostics = {
        "selected_source": selected_source,
        "minute_selected_count": len(minute_symbols),
        "fallback_count": len(fallback_symbols),
        "native_discrete_count": len(native_discrete_symbols),
        "fallback_symbols": fallback_symbols,
        "native_discrete_symbols": native_discrete_symbols,
        "minute_status": (minute or {}).get("status") if minute else "ERROR",
        "minute_coverage_ratio": (minute or {}).get("coverage_ratio") if minute else None,
        "minute_production_usable_ratio": quality.get("production_usable_ratio"),
        "minute_formal_gate_pass": quality.get("formal_gate_pass"),
        "minute_error": minute_error,
        "discrete_status": discrete.get("status"),
    }
    return selected, diagnostics


def load_node_local_formal_discovery(root: Path, current: dict) -> dict | None:
    """Read the compact same-node Discovery contract before the large context.

    The full query context remains a fallback for backward compatibility, but a
    valid compact projection is the canonical downstream read path.  This is
    deliberately fail-closed on market node/snapshot identity.
    """
    projection = load_json(root / "data" / "state" / "formal_discovery_current.json", {})
    query = load_json(root / "data" / "state" / "query_context.json", {})
    query_discovery = query.get("formal_etf_discovery") if isinstance(query, dict) else None
    sources = [item for item in (projection, query_discovery) if isinstance(item, dict)]

    current_market_date = str(current.get("market_date") or "")
    current_node = str(current.get("latest_valid_node") or "")
    current_snapshot = str(current.get("latest_snapshot") or "")
    snapshot=load_json(root/current_snapshot,{}) if current_snapshot else {}
    exact_identity=_snapshot_sha(snapshot) if snapshot else None
    candidates = []
    for discovery in sources:
        status = str(discovery.get("status") or "").upper()
        if status not in {"READY", "PASS", "DEGRADED"}:
            continue
        if str(discovery.get("market_date") or "") != current_market_date:
            continue
        if str(discovery.get("latest_valid_node") or "").lower() != current_node.lower():
            continue
        discovery_snapshot = str(discovery.get("latest_snapshot") or "")
        if current_snapshot and discovery_snapshot != current_snapshot:
            continue
        bound_identity=discovery.get("source_snapshot_identity")
        if exact_identity and bound_identity!=exact_identity:
            continue
        if bound_identity and not exact_identity:
            continue
        candidates.append(discovery)

    if not candidates:
        return None

    # Prefer the exact current-snapshot binding, then the newest generated
    # artifact. Never let an older query_context copy mask a newer canonical
    # Discovery projection, and never let a stale projection mask a newer
    # request-context copy that is already bound to the same snapshot.
    def generated_at(item: dict) -> str:
        return str(item.get("generated_at_beijing") or item.get("formed_at_beijing") or "")

    return projection if projection in candidates else max(candidates, key=generated_at)


def refresh_current_relative_research(root: Path, current: dict) -> bool:
    """Cheap same-node research from existing local prices, not a second scan."""
    path=current.get("latest_snapshot")
    snapshot=load_json(root/path,{}) if path else {}
    if not path or snapshot.get("market_date")!=current.get("market_date") or snapshot.get("quality_status") not in {"PASS","DEGRADED"}:
        return False
    relative=build_relative_strength(build_daily_features(root,current,path,snapshot))
    relative_path=root/"data/state/relative_strength.json"
    delta_path=root/"data/state/research_evidence_delta.json"
    prior=load_json(relative_path,{})
    old_delta=load_json(delta_path,{})
    if ({k:v for k,v in prior.items() if k!="generated_at"}=={k:v for k,v in relative.items() if k!="generated_at"}
            and old_delta.get("source_snapshot")==path and old_delta.get("as_of_beijing")==relative.get("as_of_beijing")):
        return False
    atomic_json_write(relative_path,relative)
    atomic_json_write(delta_path,build_research_evidence_delta(root))
    return True


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--decision-ready-only",
        action="store_true",
        help="reuse persisted non-critical research/enrichment facts while rebuilding the canonical decision context",
    )
    parser.add_argument(
        "--manual-close-recovery",
        action="store_true",
        help="rebuild fixed-slot or manual close derived state without reusing request-bound query identity or PIT time",
    )
    parser.add_argument("--learning-summary-only",action="store_true",help="consume same-close published learning only; do not rebuild market facts")
    parser.add_argument("--read-projections-only", action="store_true", help="recover verified same-batch Market read mirrors and compact duplicated decision evidence")
    args = parser.parse_args()
    if args.read_projections_only:
        current = read_current(ROOT)
        path = ROOT / "data/state/decision_context.json"
        decision = load_json(path,{})
        if not same_current(decision,current):
            print(json.dumps({"status":"SKIPPED_BATCH_MISMATCH"}))
            return
        mirrors = market_mirror_updates(ROOT,current,decision)
        for name,evidence in mirrors.items():
            atomic_json_write(ROOT / "data/state" / (name+".json"),evidence)
        refreshed=refresh_current_relative_research(ROOT,current)
        compact = compact_decision(decision)
        summary=build_research_evidence_summary(ROOT)
        old_evidence=compact.get("research_evidence") or {}
        # Preserve independent historical outcome/other risk evidence; update
        # only relative-strength/delta read summary fields.
        compact={**compact,"research_evidence":{**old_evidence,**{k:v for k,v in summary.items() if k!="skfolio_risk_evidence"}}}
        if compact != decision:
            atomic_json_write(path,compact)
        print(json.dumps({"status":"READY","mirrors":list(mirrors),"decision_compacted":compact!=decision,"relative_rebuilt":refreshed,"snapshot":current.get("latest_snapshot")}))
        return
    if args.learning_summary_only:
        print(json.dumps(refresh_published_learning_summary(ROOT),ensure_ascii=False))
        return
    decision_ready_only = bool(args.decision_ready_only)
    manual_close_recovery = bool(args.manual_close_recovery)
    timing = {"state_builder_started_at": now_utc()}
    current = read_current(ROOT)
    timing["current_published_at"] = str(current.get("captured_at") or "")
    path_features, path_selection = select_intraday_path_features(ROOT)
    atomic_json_write(ROOT / "data" / "state" / "intraday_path_features.json", path_features)

    market_regime = build_market_regime_context(ROOT)
    timing["market_regime_ready_at"] = now_utc()
    atomic_json_write(ROOT / "data" / "state" / "market_regime_context.json", market_regime)

    market_structure = build_market_structure_context(ROOT)
    timing["market_structure_ready_at"] = now_utc()
    atomic_json_write(ROOT / "data" / "state" / "market_structure_context.json", market_structure)

    if decision_ready_only:
        refresh_current_relative_research(ROOT,current)
        # These are canonical, read-only/enrichment facts. Rebuilding them here
        # cannot improve the request-bound decision unless their own evidence
        # has changed; their owners/workflows remain responsible for refresh.
        research = load_json(ROOT / "data" / "state" / "research_context.json", {"status": "REUSED", "read_only": True})
        evidence_delta = load_json(ROOT / "data" / "state" / "research_evidence_delta.json", {"items": [], "status": "REUSED"})
        execution_quality = load_json(ROOT / "data" / "state" / "execution_quality.json", {"status": "REUSED"})
        skfolio_risk = load_json(ROOT / "data" / "state" / "skfolio_risk_evidence.json", {"status": "REUSED"})
    else:
        research = build_research_features(ROOT)
        evidence_delta = build_research_evidence_delta(ROOT)
        atomic_json_write(ROOT / "data" / "state" / "research_evidence_delta.json", evidence_delta)
        execution_quality = build_execution_quality(ROOT)
        atomic_json_write(ROOT / "data" / "state" / "execution_quality.json", execution_quality)
        skfolio_risk = build_skfolio_risk_evidence(ROOT)
        atomic_json_write(ROOT / "data" / "state" / "skfolio_risk_evidence.json", skfolio_risk)
    skfolio_summary = compact_skfolio_risk(skfolio_risk)

    if decision_ready_only:
        share_flow = load_json(ROOT / "data" / "state" / "etf_share_flow_evidence.json", {"status": "REUSED"})
        margin_financing = load_json(ROOT / "data" / "state" / "margin_financing_evidence.json", {"status": "REUSED"})
        low_cost_alpha = load_json(ROOT / "data" / "state" / "low_cost_alpha_evidence.json", {"status": "REUSED"})
        active_return = load_json(ROOT / "data" / "state" / "active_return_evidence.json", {"status": "REUSED"})
    else:
        share_flow = build_etf_share_flow_evidence(ROOT)
        atomic_json_write(ROOT / "data" / "state" / "etf_share_flow_evidence.json", share_flow)
        margin_financing = build_margin_financing_evidence(ROOT)
        atomic_json_write(ROOT / "data" / "state" / "margin_financing_evidence.json", margin_financing)
        low_cost_alpha = build_low_cost_alpha_evidence(ROOT)
        atomic_json_write(ROOT / "data" / "state" / "low_cost_alpha_evidence.json", low_cost_alpha)
        active_return = build_active_return_evidence(ROOT)
        atomic_json_write(ROOT / "data" / "state" / "active_return_evidence.json", active_return)
    share_flow_summary = compact_share_flow(share_flow)
    margin_financing_summary = compact_margin_financing(margin_financing)

    contribution_audit = load_json(ROOT / "data" / "state" / "research_contribution_audit.json", {})
    contribution_summary = compact_contribution_audit(contribution_audit)

    research_master = load_json(ROOT / "data" / "state" / "research_master_candidates.json", {})
    if not decision_ready_only:
        atomic_json_write(ROOT / "data" / "state" / "research_context.json", {
        **research,
        "read_only": True,
        "decision_boundary": "研究层向当前决策提供经过归纳的市场、ETF与打新底仓研究证据，可直接改变候选比较、风险收益、持仓/卖出、金额及资金来源/去向判断；不得绕过MASTER生成交易动作或自动交易。",
        "current_decision_use": "正式盘中先读市场层，再统一比较现金、持仓/观察ETF与当前打新底仓；研究结论先归纳后进入执行判断，正式决策只记录真正改变机会、持有/卖出、金额或资金来源/去向的research_evidence_used。",
        "market_regime_context": market_regime,
        "candidate_selection_contract": market_structure.get("candidate_selection_contract") or {},
        "market_structure_summary": {
            "status": market_structure.get("status"),
            "as_of_beijing": market_structure.get("as_of_beijing"),
            "item_count": len(market_structure.get("items") or []),
            "history_available_count": sum(1 for x in (market_structure.get("items") or []) if (x.get("historical_context") or {}).get("status") == "READY"),
        },
        "master_feedback": "研究层可形成MASTER维护输入，但retrospective contribution/outcome attribution与MASTER-maintenance inventory属于慢路径/on-demand维护，不在每次当前决策context rebuild中重算；只有通过MASTER第8.1正式研究转化机制的高质量专项研究，或多个真实CASE反复暴露的同类问题，才允许正式修改MASTER。",
        "optimization_principle": "不打造完美交易系统；复杂度只有在改善事前收益效率、风险边界、执行质量或复盘学习时才保留。长期未改变任何正式决策且无独立风险/复盘价值的研究模块才进入删除审查。",
        "validated_evidence_summary": {
            "market_regime": market_regime,
            "market_structure": market_structure,
            "skfolio_risk": skfolio_summary,
            "etf_share_flow": share_flow_summary,
            "margin_financing": margin_financing_summary,
            "opening_residual_561980": low_cost_alpha.get("opening_residual_561980") or {},
            "selling_exhaustion": low_cost_alpha.get("selling_exhaustion") or {},
            "margin_feedback_interaction": low_cost_alpha.get("margin_feedback_interaction") or {},
            "active_return": active_return,
        },
        "research_contribution_audit": contribution_summary,
        "paths": {
            "daily_features": "events/research/daily_features/<market_date>.json",
            "market_regime_context": "data/state/market_regime_context.json",
            "market_structure_context": "data/state/market_structure_context.json",
            "relative_strength": "data/state/relative_strength.json",
            "evidence_delta": "data/state/research_evidence_delta.json",
            "evidence_history": "events/research/evidence_snapshots/<market_date>/*.json",
            "execution_quality": "data/state/execution_quality.json",
            "skfolio_risk_evidence": "data/state/skfolio_risk_evidence.json",
            "etf_share_flow_evidence": "data/state/etf_share_flow_evidence.json",
            "margin_financing_evidence": "data/state/margin_financing_evidence.json",
            "low_cost_alpha_evidence": "data/state/low_cost_alpha_evidence.json",
            "low_cost_alpha_conversion_review": "research/backtests/low_cost_alpha_formal_conversion_review.json",
            "active_return_evidence": "data/state/active_return_evidence.json",
            "research_contribution_audit": "data/state/research_contribution_audit.json",
            "historical_backfill_status": "data/state/historical_backfill_status.json",
            "provider_metrics": "data/state/provider_metrics.json",
            "decision_events": "events/decisions/<decision_id>.json",
            "decision_outcomes": "events/research/decision_outcomes/<decision_id>.json",
            "master_candidates": "data/state/research_master_candidates.json (slow-path/on-demand input; not regenerated by build_state_context)",
        },
        })

    phase4 = build_phase4_automation(ROOT)
    candidate = build_dashboard_candidate(ROOT)
    timing["full_state_context_observation_at"] = now_utc()
    formal_discovery = load_node_local_formal_discovery(ROOT, current)
    if isinstance(formal_discovery,dict) and formal_discovery.get("source_snapshot_identity"):
        # No network/replay here: re-read the exact producer-owned quotes at
        # the actual decision-context cutoff, rejecting expired live facts.
        formal_discovery=attach_formal_quotes(formal_discovery,{"quotes":[],
            "generated_at_beijing":datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")})
    # A manual close is a derived-state recovery, not a Formal Decision replay.
    # Never let an old request-bound context provide identity or requested_at
    # for this run; current formal facts remain the only source for the rebuild.
    query_context = {} if manual_close_recovery else load_json(ROOT / "data" / "state" / "query_context.json", {})
    if not same_current(query_context,current):
        query_context = {}
    request_time_text = str(((query_context.get("decision_fact_pack") or {}).get("trigger") or {}).get("requested_at_beijing") or "")
    request_time = None
    if request_time_text and not manual_close_recovery:
        try:
            request_time = datetime.fromisoformat(request_time_text.replace("Z", "+00:00"))
        except ValueError:
            request_time = None
    context = build_decision_context(
        ROOT,
        observability=build_decision_trace(ROOT, timing),
        formal_discovery=formal_discovery,
        decision_request_time=request_time,
    )
    # Preserve the canonical request identity in every derived decision context.
    # The query context is the request-bound source for this build; an empty or
    # mismatched identity must never be allowed to look READY downstream.
    decision_trigger = (query_context.get("decision_fact_pack") or {}).get("trigger") or {}
    trigger_identity = {
        key: str(decision_trigger.get(key) or "").strip()
        for key in ("request_id", "parent_request_id", "task_run_id", "occurrence_id", "source", "entry_mode", "requested_at_beijing", "market_date")
    }
    # Canonical Formal Decision requests use the request itself as their parent
    # when the upstream query projection omits only parent_request_id. Preserve
    # all other identity fields and let the gate reject any conflicting value.
    if not trigger_identity["parent_request_id"] and trigger_identity["request_id"]:
        trigger_identity["parent_request_id"] = trigger_identity["request_id"]
    context["request_id"] = trigger_identity["request_id"]
    context["parent_request_id"] = trigger_identity["parent_request_id"]
    context["task_run_id"] = trigger_identity["task_run_id"]
    context["occurrence_id"] = trigger_identity["occurrence_id"]
    context.setdefault("observability", {})["trigger"] = trigger_identity
    context["decision_trigger"] = {
        **(context.get("decision_trigger") or {}),
        **trigger_identity,
        "request_bound": bool(trigger_identity["request_id"]),
    }
    update_holding_risk_projection(ROOT, context)
    # Carry the same-node Discovery evidence for every held ETF into the
    # existing Formal Decision context. This is a read-only evidence projection:
    # it does not turn holdings into Discovery candidates or create sell actions.
    discovery_reviews = []
    if isinstance(formal_discovery, dict):
        nested_discovery = formal_discovery.get("discovery")
        if isinstance(nested_discovery, dict):
            discovery_reviews = nested_discovery.get("holding_reviews") or []
        if not isinstance(discovery_reviews, list):
            discovery_reviews = formal_discovery.get("holding_reviews") or []
    context["holding_discovery_reviews"] = [
        item for item in discovery_reviews if isinstance(item, dict)
    ]
    context["holding_discovery_review_contract"] = {
        "source": "SAME_NODE_FORMAL_DISCOVERY",
        "read_only": True,
        "purpose": "为全部实际持仓提供Discovery历史、结构、成交量和换手率证据，供MASTER Formal Decision结合账户事实、固定止盈止损和资本竞争判断继续持有、减仓或退出。",
        "not_an_action": "holding_discovery_reviews不得单独生成卖出、减仓、买入、Trial、Confirm、金额或订单。",
        "missing_evidence": "未准入或证据不可用时必须保留状态，不得解释为结构失效、卖出资格或机会为零。",
    }
    context.setdefault("research_evidence", {})["market_regime_context"] = market_regime
    context["research_evidence"]["market_structure_context"] = market_structure
    context["research_evidence"]["skfolio_risk_evidence"] = skfolio_summary
    context["research_evidence"]["etf_share_flow_evidence"] = share_flow_summary
    context["research_evidence"]["margin_financing_evidence"] = margin_financing_summary
    context["research_evidence"]["active_return_evidence"] = active_return
    context["research_evidence"]["research_contribution_audit"] = contribution_summary
    context["market_regime_context"] = market_regime
    context["candidate_selection_contract"] = market_structure.get("candidate_selection_contract") or {}
    context["market_regime_context_file"] = "data/state/market_regime_context.json"
    context["market_structure_context_file"] = "data/state/market_structure_context.json"
    context["skfolio_risk_evidence_file"] = "data/state/skfolio_risk_evidence.json"
    context["etf_share_flow_evidence_file"] = "data/state/etf_share_flow_evidence.json"
    context["margin_financing_evidence_file"] = "data/state/margin_financing_evidence.json"
    context["active_return_evidence_file"] = "data/state/active_return_evidence.json"
    context["research_contribution_audit_file"] = "data/state/research_contribution_audit.json"
    context["research_master_candidates"] = research_master
    context["execution_quality"] = execution_quality
    context["formal_decision_research_attribution_contract"] = {
        "field": "research_evidence_used",
        "max_items": 3,
        "item_fields": ["evidence_id", "security_code", "change", "decision_effect"],
        "rule": "只记录实际改变本次机会、金额、持仓或卖出判断的研究证据；若研究没有实质贡献，显式写空列表。不得自动把decision_context中存在的证据视为已使用。",
    }
    required_context_present = {
        "market_level_analysis": market_regime.get("status") in {"READY", "DEGRADED"} and bool(market_regime.get("indices")),
        "candidate_selection_contract": bool(context.get("candidate_selection_contract")),
        "market_structure_context": market_structure.get("status") == "READY" and bool(market_structure.get("items")),
        "historical_position_and_trend": all((x.get("historical_context") or {}).get("historical_zone") and (x.get("historical_context") or {}).get("trend_state") for x in (market_structure.get("items") or [])),
        "intraday_path_and_extreme_sequence": all((x.get("intraday_context") or {}).get("morphology") and (x.get("intraday_context") or {}).get("extreme_sequence") for x in (market_structure.get("items") or [])),
        "time_normalized_turnover_acceptance": all((x.get("turnover_acceptance_context") or {}).get("status") in {"READY", "DEGRADED"} for x in (market_structure.get("items") or [])),
    }
    context["formal_intraday_response_contract"] = {
        "schema_version": "1.1",
        "scope": "FORMAL_INTRADAY_DECISION",
        "rule": "正式盘中回复必须先完成市场层分析，再形成账户风险、生命周期和唯一主候选；不得只读取价格、持仓/观察ETF、涨幅或上一轮主候选。",
        "required_before_main_candidate": [
            "先读取market_regime_context，完成上证指数（000001）、创业板指（399006）、ETF市场宽度和风格/风险偏好分析；必要时再读取海外/亚洲反馈",
            "读取candidate_selection_contract",
            "重新统一比较持仓ETF、观察ETF、当前打新底仓与现金，不自动沿用上一轮主候选",
            "对主候选显式解释历史位置与趋势、日内路径与极值时序、时间归一化成交承接、风险收益或下一单位资本效率",
            "横截面涨幅、名次与相对强弱仅作验证证据",
        ],
        "required_market_analysis": [
            "上证指数（000001）当日涨跌、日内位置与路径",
            "创业板指（399006）当日涨跌、日内位置与路径",
            "ETF全集上涨/下跌宽度与中位收益",
            "上证与创业板的风格差异和风险偏好",
            "海外/亚洲信息仅在时点有效且与当前假设相关时使用，并说明是否与A股反馈背离",
        ],
        "required_candidate_evidence": ["historical_position_and_trend", "intraday_path_and_extreme_sequence", "time_normalized_turnover_acceptance", "risk_reward_or_capital_efficiency"],
        "missing_evidence_rule": "任一必需证据缺失时必须显式标记MISSING或DEGRADED并说明影响，不得静默跳过后直接维持或生成主候选。",
        "previous_candidate_rule": "previous_main_candidate只作连续性参考，不得自动继承；每个正式盘中节点必须重新进入统一比较。若继续保留上一主候选，必须说明本节点的新结构证据为何独立支持继续保留。",
        "cross_section_rule": "当日涨幅、横截面名次和相对指数强弱只能验证候选，不得产生主候选。",
        "market_analysis_rule": "市场层分析必须先于持仓和候选分析；禁止只围绕持仓ETF和观察ETF写回复而不解释指数、市场宽度及风格环境。",
        "refresh_rule": "EXPLICIT_LATEST/当前/最新行情请求只能在请求后新CURRENT满足requested_market_time后形成正式决策；正式决策data_as_of_beijing不得早于requested_market_time。",
        "submission_expectation": "若formal_decision包含main_candidate，回复/提交应能明确指出已消费market_regime_context、market_structure_context及上一主候选已重新比较；否则按DECISION_CONTEXT_INCOMPLETE处理。",
        "non_blocking": True,
        "decision_boundary": "本契约只约束ChatGPT盘中决策的读取与表达完整性，不生成风险许可、生命周期、机会状态、金额、卖出份额或订单。",
    }
    context["formal_intraday_context_completeness"] = {
        "status": "READY" if all(required_context_present.values()) else "DECISION_CONTEXT_INCOMPLETE",
        "required_context_present": required_context_present,
        "note": "该状态只证明机器上下文已具备市场层+标的层正式盘中分析所需结构，不等于ChatGPT已实际消费；正式回复仍必须遵守formal_intraday_response_contract。",
    }
    context["intraday_path_production_selection"] = path_features.get("production_selection") or {}
    context["runtime_optimization"] = {
        "mode": "DECISION_READY_ONLY_REUSE" if decision_ready_only else "FULL_REBUILD",
        "decision_ready_boundary": "account_holdings_current_market_required_discovery_and_capital_facts",
        "reused_enrichment_facts": bool(decision_ready_only),
        "reused_fact_files": [
            "research_context.json",
            "research_evidence_delta.json",
            "execution_quality.json",
            "skfolio_risk_evidence.json",
            "etf_share_flow_evidence.json",
            "margin_financing_evidence.json",
            "low_cost_alpha_evidence.json",
            "active_return_evidence.json",
            "research_execution_summary.json",
        ] if decision_ready_only else [],
        "eligibility_rule": "reuse is canonical and evidence-bound; no fixed-minute qualification or PIT/freshness relaxation",
        "trade_authority": False,
    }
    atomic_json_write(ROOT / "data" / "state" / "dashboard_update_candidate.json", candidate)
    # Factual Dashboard fields are a maintained projection of canonical state.
    # This does not promote permissions, lifecycle decisions, amounts or orders.
    sync_dashboard_projection(ROOT, decision_context=context)
    context["observability"]["timing"]["decision_context_written_at"] = now_utc()
    atomic_json_write(ROOT / "data" / "state" / "decision_context.json", compact_decision(context))
    if decision_ready_only:
        research_execution_summary = load_json(ROOT / "data" / "state" / "research_execution_summary.json", {"mode": "REUSED"})
    else:
        research_execution_summary = build_research_execution_bridge(ROOT)
    print(json.dumps({
        "ok": True,
        "account_fact_status": context["account_fact_status"],
        "intraday_path_status": path_features.get("status"),
        "intraday_path_feature_count": len(path_features.get("features") or []),
        "intraday_path_selected_source": path_selection.get("selected_source"),
        "intraday_path_minute_selected_count": path_selection.get("minute_selected_count"),
        "intraday_path_fallback_count": path_selection.get("fallback_count"),
        "intraday_path_fallback_symbols": path_selection.get("fallback_symbols"),
        "minute_path_status": path_selection.get("minute_status"),
        "minute_path_coverage_ratio": path_selection.get("minute_coverage_ratio"),
        "minute_path_production_usable_ratio": path_selection.get("minute_production_usable_ratio"),
        "minute_path_formal_gate_pass": path_selection.get("minute_formal_gate_pass"),
        "market_regime_status": market_regime.get("status"),
        "market_structure_status": market_structure.get("status"),
        "market_structure_item_count": len(market_structure.get("items") or []),
        "market_structure_history_available_count": sum(1 for x in (market_structure.get("items") or []) if (x.get("historical_context") or {}).get("status") == "READY"),
        "formal_intraday_context_completeness": context["formal_intraday_context_completeness"]["status"],
        "research_status": research.get("status"),
        "research_daily_feature_count": research.get("daily_feature_count", 0),
        "research_relative_strength_count": research.get("relative_strength_count", 0),
        "research_evidence_delta_count": len(evidence_delta.get("items") or []),
        "skfolio_risk_status": skfolio_risk.get("status"),
        "skfolio_use_in_current_decision": skfolio_risk.get("use_in_current_decision", False),
        "etf_share_flow_status": share_flow.get("status"),
        "etf_share_flow_use_in_current_decision": share_flow.get("use_in_current_decision", False),
        "margin_financing_status": margin_financing.get("status"),
        "margin_financing_use_in_current_decision": margin_financing.get("use_in_current_decision", False),
        "active_return_status": active_return.get("status"),
        "active_return_use_in_current_decision": active_return.get("use_in_current_decision", False),
        "research_attribution_explicit_coverage": (contribution_audit.get("decision_attribution") or {}).get("explicit_coverage_ratio", 0),
        "research_attributed_trade_count": (contribution_audit.get("trade_attribution") or {}).get("attributed_trade_count", 0),
        "execution_quality_sample_count": execution_quality.get("execution_cost_sample_count", 0),
        "research_master_candidate_count": len(research_master.get("candidates") or []),
        "research_execution_bridge_status": research_execution_summary.get("mode"),
        "ipo_base_stock_research_count": len(research_execution_summary.get("ipo_base_stock_evidence") or []),
        "trade_decision_generated": False,
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
