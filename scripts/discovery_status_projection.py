"""Read-only current Discovery observation for the market workflow and Dashboard.

One shared renderer consumes existing canonical files. It neither produces
quotes nor creates candidates, opportunity states or trading permissions.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
from typing import Any


CURRENT_PATH = "data/state/CURRENT.json"
DISCOVERY_PATH = "data/state/formal_discovery_current.json"
PULSE_PATH = "data/state/discovery_pulse_latest.json"
DECISION_PATH = "data/state/decision_context.json"
OPPORTUNITY_PATH = "data/state/formal_opportunity_current.json"


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _read(root: Path, relative: str) -> dict:
    try:
        return _dict(json.loads((root / relative).read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return {}


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _value(value: Any) -> str:
    return str(value) if value not in (None, "") else ""


def _same_node(current: dict, value: dict) -> bool:
    return all(_value(current.get(key)) and _value(current.get(key)) == _value(value.get(key))
               for key in ("market_date", "latest_snapshot")) and (
        bool(_value(current.get("latest_valid_node")))
        and _value(current.get("latest_valid_node")).lower() == _value(value.get("latest_valid_node")).lower()
    )


def _candidate_list(discovery: dict) -> list[dict] | None:
    rows = _dict(discovery.get("discovery")).get("candidates")
    if not isinstance(rows, list):
        rows = discovery.get("candidates")
    if not isinstance(rows, list):
        return None
    if any(not isinstance(row, dict) or not _value(row.get("code")) for row in rows):
        return None
    codes = [_value(row["code"]) for row in rows]
    if (len(codes) != len(set(codes)) or discovery.get("candidate_count") != len(rows)
            or any(_value(row.get("object_role")).upper() == "HOLDING" for row in rows)):
        return None
    return rows


def _candidate_summary(row: dict) -> dict:
    priority = _dict(row.get("research_priority"))
    path_data = row.get("path_evidence")
    path_count = sum(1 for p in path_data if isinstance(p, dict) and p.get("path")) if isinstance(path_data, list) else None
    return {
        "code": row.get("code"), "name": row.get("name"),
        "primary_path": row.get("opportunity_path") or priority.get("path"),
        "priority_horizon": priority.get("horizon"),
        "research_data_availability": row.get("data_availability") or _dict(row.get("historical_context")).get("status"),
        "path_evidence_count": path_count,
    }


def _decision_rows(current: dict, discovery: dict, rows: list[dict], decision: dict) -> tuple[str, dict, list[dict] | None]:
    if not decision:
        return "DECISION_CONTEXT_MISSING", {}, None
    ranking = _dict(decision.get("capital_efficiency_ranking"))
    batch = _dict(decision.get("discovery_opportunity_batch_consistency"))
    generation = _value(discovery.get("generated_at_beijing"))
    snapshot = _value(discovery.get("latest_snapshot"))
    expected = {
        "source_discovery_generated_at_beijing": generation,
        "source_discovery_latest_snapshot": snapshot,
        "source_discovery_market_date": _value(discovery.get("market_date")),
        "source_discovery_latest_valid_node": _value(discovery.get("latest_valid_node")),
    }
    if (
        not _same_node(current, _dict(decision.get("current"))) or not generation
        or any(not value or _value(ranking.get(key)) != value for key, value in expected.items())
        or str(batch.get("status") or "").upper() != "ALIGNED"
        or _value(batch.get("discovery_generated_at_beijing")) != generation
        or _value(batch.get("opportunity_source_generated_at_beijing")) != generation
        or _value(batch.get("discovery_latest_snapshot")) != snapshot
        or _value(batch.get("opportunity_source_latest_snapshot")) != snapshot
    ):
        return "DECISION_CONTEXT_NOT_SAME_BATCH", {}, None
    inputs = ranking.get("observation_eligibility_inputs")
    if not isinstance(inputs, list) or any(not isinstance(row, dict) for row in inputs):
        return "DECISION_CONTEXT_INPUTS_MISSING", {}, None
    codes = [_value(row.get("code")) for row in inputs]
    if (
        not all(codes) or len(codes) != len(set(codes))
        or set(codes) != {_value(row["code"]) for row in rows}
        or ranking.get("formal_discovery_candidate_count") != len(rows)
    ):
        return "DECISION_CONTEXT_CANDIDATE_SET_MISMATCH", {}, None
    return "ALIGNED_RESEARCH_INPUTS", batch, inputs


def _quote_category(input_row: dict, node: str, snapshot_identity: str) -> str:
    """Count the formal consumer's actual quote+fitness, never Discovery spot."""
    evidence = _dict(input_row.get("discovery_evidence"))
    status = _value(input_row.get("formal_quote_status") or evidence.get("formal_quote_status")).upper()
    nested_status = _value(evidence.get("formal_quote_status")).upper()
    if nested_status and status != nested_status:
        return "unconfirmed_count"
    if status in {"UNAVAILABLE", "FAILED", "FAIL", "MISSING"}:
        return "unavailable_count"
    quote = _dict(input_row.get("formal_quote") or evidence.get("formal_quote"))
    fitness = _dict(input_row.get("formal_quote_evidence_fitness") or evidence.get("formal_quote_evidence_fitness"))
    price = next((quote[key] for key in ("price", "latest_price", "close") if quote.get(key) is not None), None)
    try:
        valid_price = not isinstance(price, bool) and float(price) > 0 and float(price) < float("inf")
    except (TypeError, ValueError):
        valid_price = False
    # The existing formal quote owner certifies its object fact and fitness.
    # A missing proof or contradictory reference/execution flag is unknown,
    # not a new independent quote result.
    quote_code = _value(quote.get("code") or quote.get("symbol") or quote.get("object_code")).upper().replace(".SH", "").replace(".SZ", "")
    if (
        not valid_price or fitness.get("object_fact") is not True or not snapshot_identity
        or quote.get("bound_snapshot_identity") != snapshot_identity
        or (quote_code and quote_code != _value(input_row.get("code")))
    ):
        return "unconfirmed_count"
    freshness = _value(quote.get("freshness")).upper()
    if status == "SESSION_REFERENCE_READY" and freshness == "SESSION_REFERENCE" and fitness.get("executable_price") is False:
        return "reference_count"
    if status == "READY" and freshness == "FRESH" and fitness.get("executable_price") is True:
        if node.lower() not in {"close", "1500", "1130", "midday"}:
            return "executable_count"
        return "unconfirmed_count"
    if status in {"READY", "SESSION_REFERENCE_READY"} and fitness.get("executable_price") is False:
        return "non_executable_other_count"
    return "unconfirmed_count"


def _opportunity_projection(current: dict, discovery: dict, opportunity: dict) -> dict:
    if not opportunity:
        return {"status": "OPPORTUNITY_PROJECTION_MISSING", "count": None}
    if (
        not _same_node(current, opportunity)
        or not _value(discovery.get("generated_at_beijing"))
        or opportunity.get("source_discovery_generated_at_beijing") != discovery.get("generated_at_beijing")
        or opportunity.get("source_discovery_latest_snapshot") != discovery.get("latest_snapshot")
    ):
        return {"status": "OPPORTUNITY_PROJECTION_NOT_SAME_BATCH", "count": None}
    status = _value(opportunity.get("status")).upper()
    # Pending/unknown are not zero. Only a completed, same-batch
    # MASTER-owned projection can carry a numeric opportunity count.
    count = _count(opportunity.get("opportunity_count")) if status == "DECIDED" else None
    if count is not None and (
        opportunity.get("decision_owner") != "MASTER_FORMAL_DECISION"
        or not isinstance(opportunity.get("opportunities"), list)
        or len(opportunity["opportunities"]) != count
    ):
        count = None
    return {"status": status or "OPPORTUNITY_PROJECTION_STATUS_UNKNOWN", "count": count}


def build_discovery_status(root: Path, *, decision_context: dict | None = None, consume_decision: bool = True) -> dict:
    """Project the exact current market node; missing/old batches remain unknown."""
    current = _read(root, CURRENT_PATH)
    discovery = _read(root, DISCOVERY_PATH)
    pulse = _dict(_read(root, PULSE_PATH).get("latest"))
    result = {
        "mode": "AUTHORITATIVE_DISCOVERY_RESULT",
        "market_date": current.get("market_date"),
        "latest_valid_node": current.get("latest_valid_node"),
        "latest_snapshot": current.get("latest_snapshot"),
        "generated_at_beijing": None, "source_snapshot_identity": None,
        "generation_identity": None, "status": None, "coverage_status": None,
        "projection_status": "CURRENT_OR_DISCOVERY_MISSING",
        "pulse_binding": "PULSE_NOT_READ_BACK",
        "research_scan": None, "candidate_count": None, "candidate_codes": None,
        "provider_acquisition_diagnostics": None, "research_feedback_summary": None,
        "candidate_research_data_availability_counts": None,
        "highlight_horizon_counts": None, "candidate_set_status": "UNCONFIRMED",
        "formal_handoff": {"status": "DISCOVERY_NOT_READ_BACK", "count": None},
        "formal_candidate_quotes": {"status": "DISCOVERY_NOT_READ_BACK", "reference_count": None,
            "executable_count": None, "non_executable_other_count": None,
            "unavailable_count": None, "unconfirmed_count": None},
        "formal_opportunity": {"status": "DISCOVERY_NOT_READ_BACK", "count": None},
        "source_files": [DISCOVERY_PATH, PULSE_PATH, DECISION_PATH, OPPORTUNITY_PATH],
        "boundary": "RESEARCH_EVIDENCE_ONLY_NOT_OPPORTUNITY_QUALIFICATION_OR_TRADE_ACTION",
    }
    if not current or not discovery:
        return result
    if not _same_node(current, discovery):
        result["projection_status"] = "DISCOVERY_NOT_SAME_CURRENT_NODE"
        return result
    result.update({k: discovery.get(k) for k in (
        "generated_at_beijing", "source_snapshot_identity", "generation_identity", "status", "coverage_status",
    )})
    snapshot_path = _value(current.get("latest_snapshot"))
    snapshot = _read(root, snapshot_path) if snapshot_path.startswith("data/market/snapshots/") else {}
    source_identity = _value(discovery.get("source_snapshot_identity"))
    if not snapshot or not source_identity:
        result["projection_status"] = "DISCOVERY_SOURCE_SNAPSHOT_UNVERIFIED"
        return result
    actual_identity = hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    if actual_identity != source_identity:
        result["projection_status"] = "DISCOVERY_SOURCE_SNAPSHOT_IDENTITY_MISMATCH"
        return result
    if _value(discovery.get("status")).upper() not in {"READY", "PASS", "COMPLETE", "DEGRADED"}:
        result["projection_status"] = "DISCOVERY_RESULT_UNAVAILABLE"
        return result
    generation = _value(discovery.get("generation_identity"))
    pulse_generation = _value(pulse.get("identity"))
    if generation and pulse_generation:
        if (
            generation != pulse_generation
            or discovery.get("source_snapshot_identity") != pulse.get("source_snapshot_identity")
            or discovery.get("latest_snapshot") != pulse.get("latest_snapshot")
        ):
            result["pulse_binding"] = "PULSE_IDENTITY_MISMATCH"
            result["projection_status"] = "DISCOVERY_PULSE_NOT_SAME_BATCH"
            return result
        result["pulse_binding"] = "SAME_DISCOVERY_BATCH"
    result["projection_status"] = "ALIGNED_CURRENT_NODE"
    inner = _dict(discovery.get("discovery"))
    scan = _dict(inner.get("research_scan"))
    coverage = _dict(scan.get("coverage"))
    if scan:
        # Do not replicate the full 285-item priority order, raw research
        # traces, per-provider histories or full path evidence into a log.
        result["research_scan"] = {
            "status": scan.get("status"),
            "research_coverage_status": scan.get("research_coverage_status"),
            "coverage": {key: _count(coverage.get(key)) for key in (
                "passed_identity_count", "observable_research_count", "identity_with_path_count",
                "not_observable_count", "distinct_highlight_exposures", "priority_exposure_count",
                "highlight_capacity", "highlight_count",
            )},
            "highlight_count": _count(scan.get("highlight_count")),
            "producer_formal_handoff_count": _count(scan.get("formal_handoff_count")),
            "path_counts": {str(k): _count(v) for k, v in _dict(scan.get("path_counts")).items()},
            "horizon_path_schedule": scan.get("horizon_path_schedule"),
            "horizon_path_competition": scan.get("horizon_path_competition"),
            "reference_cohort": scan.get("reference_cohort"),
            "learning_status": scan.get("learning_status"),
            "historical_analog_learning_status": scan.get("historical_analog_learning_status"),
            "provider_repair_scope": scan.get("provider_repair_scope"),
            "network_repair_attempt_limit": _count(scan.get("network_repair_attempt_limit")),
            "directional_quote_eligible_count": _count(inner.get("directional_quote_eligible_count")),
            "directional_quote_reference_only_count": _count(inner.get("directional_quote_reference_only_count")),
            "scope": scan.get("scope"),
        }
    # Preserve operational acquisition observations separately from actual
    # research coverage. A fetched-history count is not the scanned universe.
    reconciliation = _dict(inner.get("broad_source_reconciliation"))
    maintenance = _dict(inner.get("history_maintenance"))
    result["provider_acquisition_diagnostics"] = {
        "scope": inner.get("history_validation_quantity_scope") or "PROVIDER_ACQUISITION_NOT_RESEARCH_COVERAGE",
        **{key: inner.get(key) for key in (
            "history_validation_status", "history_prefilter_count", "history_attempt_cap",
            "history_attempted_count", "history_succeeded_count", "history_reused_count",
            "history_repair_attempted_count", "history_failure_count", "history_validation_unattempted_count",
            "history_success_budget", "holding_history_success_budget", "opportunity_history_success_budget",
            "history_elapsed_seconds", "completed_close_feature_capture_count",
        )},
        "source_reconciliation": {key: reconciliation.get(key) for key in (
            "identity_catalog_status", "identity_catalog_count", "directional_quote_eligible_count",
            "directional_quote_reference_only_count", "pit_feature_coverage_count", "price_bridge_feature_count",
            "complete_price_window_count", "verified_completed_close_packet_count",
        )},
        "history_maintenance": {key: maintenance.get(key) for key in (
            "status", "eligible_ready_price_windows", "attempted", "confirmed", "short_history", "failed",
            "remaining_without_full_price_window", "elapsed_seconds",
        )},
        "empty_reason": discovery.get("empty_reason"), "error": inner.get("error"),
    }
    feedback = _dict(inner.get("research_feedback"))
    outcomes = _dict(feedback.get("outcomes"))
    if feedback:
        result["research_feedback_summary"] = {
            "recorded_candidates_read": feedback.get("recorded_candidates_read"),
            "prior_bound_candidates_read": feedback.get("prior_bound_candidates_read"),
            "trace_publication": feedback.get("trace_publication"),
            "trace_archive_status": feedback.get("trace_archive_status"),
            "outcomes": {key: outcomes.get(key) for key in (
                "status", "updated", "pending_evidence", "through", "cohort_coverage_updated",
            )},
        }
    rows = _candidate_list(discovery)
    if rows is None:
        result["projection_status"] = "DISCOVERY_CANDIDATES_NOT_VERIFIED"
        return result
    candidates = [_candidate_summary(row) for row in rows]
    result["candidate_count"] = len(rows)
    result["candidate_codes"] = candidates
    result["candidate_set_status"] = (
        "OBSERVED_RESEARCH_CANDIDATES" if candidates else
        "COMPLETE_NO_RESEARCH_CANDIDATES" if _value(discovery.get("status")).upper() in {"READY", "PASS", "COMPLETE"}
        and _value(discovery.get("coverage_status")).upper() == "COMPLETE" else
        "PARTIAL_NO_OBSERVED_RESEARCH_CANDIDATES"
    )
    result["candidate_research_data_availability_counts"] = dict(Counter(
        _value(row["research_data_availability"]) or "UNKNOWN" for row in candidates
    ))
    highlights = inner.get("research_highlights")
    if isinstance(highlights, list) and all(isinstance(row, dict) for row in highlights) and len(highlights) == _count(scan.get("highlight_count")):
        horizons = Counter(_value(row.get("horizon") or _dict(row.get("research_priority")).get("horizon")) or "UNKNOWN" for row in highlights)
        result["highlight_horizon_counts"] = {k: horizons[k] for k in ("T+5", "T+10", "UNKNOWN") if k in horizons or k != "UNKNOWN"}
        for key, value in horizons.items():
            if key not in result["highlight_horizon_counts"]:
                result["highlight_horizon_counts"][key] = value
    if not consume_decision:
        result["formal_handoff"]["status"] = "DECISION_STAGE_NOT_COMPLETED"
        result["formal_candidate_quotes"]["status"] = "DECISION_STAGE_NOT_COMPLETED"
        result["formal_opportunity"]["status"] = "DECISION_STAGE_NOT_COMPLETED"
        return result
    decision = decision_context if isinstance(decision_context, dict) else _read(root, DECISION_PATH)
    handoff_status, batch, inputs = _decision_rows(current, discovery, rows, decision)
    result["formal_handoff"]["status"] = handoff_status
    if inputs is None:
        result["formal_candidate_quotes"]["status"] = handoff_status
        # Independent formal opportunity fact cannot be trusted as this
        # stage's result if the consumer isn't bound to the exact discovery.
        result["formal_opportunity"]["status"] = handoff_status
        return result
    result["formal_handoff"].update(
        count=len(inputs), analysis_ready=batch.get("analysis_ready"),
        ingress_status=_dict(decision.get("capital_efficiency_ranking")).get("formal_discovery_ingress_status"),
    )
    counts = Counter(_quote_category(row, _value(current.get("latest_valid_node")), _value(discovery.get("source_snapshot_identity"))) for row in inputs)
    result["formal_candidate_quotes"] = {
        "status": "SAME_BATCH_FORMAL_CONSUMER_READBACK",
        **{key: counts[key] for key in (
            "reference_count", "executable_count", "non_executable_other_count",
            "unavailable_count", "unconfirmed_count",
        )},
    }
    result["formal_opportunity"] = _opportunity_projection(current, discovery, _read(root, OPPORTUNITY_PATH))
    return result


def render_dashboard_discovery_section(root: Path, *, decision_context: dict | None = None) -> str:
    result = build_discovery_status(root, decision_context=decision_context)
    lines = ["### 全市场机会发现（研究）", ""]
    fmt = lambda x: f"{x:,}" if isinstance(x, int) and not isinstance(x, bool) else "未确认"
    if result["projection_status"] != "ALIGNED_CURRENT_NODE":
        lines.append(f"- 当前研究结果未形成可回读的同批投影（{result['projection_status']}）；不能解释为零候选或零机会。")
    else:
        lines.append(
            f"- 市场节点：{result['market_date']} {result['latest_valid_node']}；研究形成：{result['generated_at_beijing'] or '未确认'}；"
            f"状态：{result['status'] or '未确认'} / {result['coverage_status'] or '未确认'}。"
        )
        scan = _dict(result.get("research_scan"))
        cov = _dict(scan.get("coverage"))
        if scan:
            horizons = _dict(result.get("highlight_horizon_counts"))
            lines.append(
                f"- 研究覆盖：身份 {fmt(cov.get('passed_identity_count'))}；可观测 {fmt(cov.get('observable_research_count'))}；"
                f"有路径证据 {fmt(cov.get('identity_with_path_count'))}；尚不可观测 {fmt(cov.get('not_observable_count'))}（含证据及研究范围边界，不等于待补采数量）。"
                f"重点高亮 {fmt(scan.get('highlight_count'))}（T+5 {fmt(horizons.get('T+5'))} / T+10 {fmt(horizons.get('T+10'))}）。"
            )
        else:
            lines.append("- 全市场研究覆盖字段未回读（不得以旧验证席位或候选数量替代）。")
        handoff = result["formal_handoff"]
        opportunity = result["formal_opportunity"]
        if result["candidate_set_status"] == "PARTIAL_NO_OBSERVED_RESEARCH_CANDIDATES":
            lines.append("- 当前研究覆盖降级，本批尚无可回读高亮候选，不能解释为全市场无机会。")
        if handoff["count"] is None:
            lines.append(f"- 研究候选 {fmt(result['candidate_count'])}；正式评估交接未确认（{handoff['status']}），不代表零机会。")
        else:
            lines.append(f"- 正式评估交接：{fmt(handoff['count'])} 个同批研究输入，仍由MASTER逐对象判断。")
        if opportunity["count"] is None:
            label = '待MASTER独立判断（PENDING_MASTER_DECISION）' if opportunity['status'] == 'PENDING_MASTER_DECISION' else opportunity['status']
            lines.append(f"- 正式机会层：{label}（数量未确认，不等于零）。")
        else:
            lines.append(f"- 正式机会层：{opportunity['status']}，机会数量 {fmt(opportunity['count'])}（与研究候选数量不同）。")
        quotes = result["formal_candidate_quotes"]
        if quotes["reference_count"] is None:
            lines.append(f"- 独立正式对象行情：未回读同批证据（{quotes['status']}）。")
        else:
            lines.append(
                f"- 独立正式对象行情：收盘/时段参考 {fmt(quotes['reference_count'])}；可执行价证据 {fmt(quotes['executable_count'])}；"
                f"其他非执行事实 {fmt(quotes['non_executable_other_count'])}；不可用 {fmt(quotes['unavailable_count'])}；待确认 {fmt(quotes['unconfirmed_count'])}。"
            )
    lines.append("- [Discovery事实](data/state/formal_discovery_current.json) · [同批决策上下文](data/state/decision_context.json) · [正式机会层](data/state/formal_opportunity_current.json)。研究及报价证据不产生买卖、Trial/Confirm或金额。")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=os.environ.get("ETF_SYSTEM_ROOT", str(Path(__file__).resolve().parents[1])))
    parser.add_argument("--published-commit", default="")
    parser.add_argument("--publication-outcome", default="")
    parser.add_argument("--derived-outcome", default="")
    args = parser.parse_args()
    # Published SHA is an existing workflow output after the actual push.
    # An idempotent/no-new-publication or superseded run must not appropriate
    # the possibly newer main batch in its own authoritative summary.
    if args.publication_outcome == "success" and not args.published_commit:
        result = {
            "mode": "AUTHORITATIVE_DISCOVERY_RESULT",
            "publication_status": "NO_NEW_PUBLICATION_BY_THIS_RUN",
            "boundary": "No published SHA; current main may be a preexisting or superseding batch. No claim of a new acceptance.",
        }
    else:
        result = build_discovery_status(Path(args.root), consume_decision=args.derived_outcome == "success")
        result["publication_status"] = "PUBLISHED" if args.published_commit else "NOT_PUBLISHED_BY_THIS_RUN"
        result["published_commit"] = args.published_commit or None
        if args.published_commit and result["projection_status"] != "ALIGNED_CURRENT_NODE":
            raise SystemExit(f"Published Discovery summary failed same-batch readback: {result['projection_status']}")
    text = json.dumps(result, ensure_ascii=False, indent=2)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write("## ETF market snapshot and Discovery result\n\n")
            stream.write("研究扫描、正式评估交接和独立报价事实分别列示；未形成同批事实不等于零机会。\n\n")
            stream.write("```json\n" + text + "\n```\n")


if __name__ == "__main__":
    main()
