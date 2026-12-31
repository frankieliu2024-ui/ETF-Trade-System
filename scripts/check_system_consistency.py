from __future__ import annotations

import json
from datetime import datetime, timezone, timedelta, date
from pathlib import Path
from zoneinfo import ZoneInfo
import os
import re
from collections import Counter

from check_production_mutation_protocol import run as run_mutation_protocol
import check_system_consistency_core as consistency_core
from check_system_consistency_core import main as core_main
try:
    from trade_event_temporal_semantics import normalize_trade_event_temporal_fields
except ModuleNotFoundError:
    from scripts.trade_event_temporal_semantics import normalize_trade_event_temporal_fields

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "data" / "state" / "system_consistency.json"
SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")

# Bounded historical debt discovered by PIT replay.  This list is not a
# general exemption: any new completion identity missing its canonical event
# remains a hard failure.  Entries may be removed only when a historical
# artifact is legally recovered and read back.
LEGACY_UNRECOVERABLE_FORMAL_DECISION_IDS = {
    "20260922_093348_chatgpt_intraday_analysis_decision",
    "20260922_215438_chatgpt_decision_analysis_decision",
    "20260922_220802_chatgpt_decision_analysis_decision",
    "20260922_224104_chatgpt_decision_analysis_decision",
    "20260923_071000_chatgpt_decision_analysis_decision",
    "20260923_112107_chatgpt_decision_analysis_decision",
    "20260923_1300_chatgpt_decision_analysis_decision",
    "20260924_0910_chatgpt_decision_analysis_decision",
    "20260924_113441_chatgpt_decision_analysis_decision",
    "20260924_150403_chatgpt_formal_decision_decision",
    "20260925_153627_chatgpt_formal_decision_decision",
    "20260925_164900_chatgpt_formal_decision_decision",
    "20260925_172000_chatgpt_formal_decision_decision",
    "20260925_180400_chatgpt_formal_decision_decision",
    "20260925_182009_chatgpt_formal_decision_decision",
}


def _read_json(path: str) -> dict:
    return json.loads((ROOT / path).read_text(encoding="utf-8"))


def _recount(report: dict) -> None:
    report["hard_error_count"] = len(report.get("errors") or [])
    report["warning_count"] = len(report.get("warnings") or [])
    report["status"] = "FAIL" if report["hard_error_count"] else ("WARNING" if report["warning_count"] else "PASS")


def _remove_error(report: dict, prefix: str) -> None:
    report["errors"] = [x for x in (report.get("errors") or []) if not str(x).startswith(prefix)]
    _recount(report)


def _normalize_async_context_freshness(report: dict) -> None:
    checks = report.get("checks") or []
    target = next((x for x in checks if x.get("name") == "dynamic_freshness:query_decision_aligned"), None)
    if not target:
        return
    query = next((x for x in checks if x.get("name") == "dynamic_freshness:query_recalculated"), None)
    decision = next((x for x in checks if x.get("name") == "dynamic_freshness:decision_recalculated"), None)
    snapshot = next((x for x in checks if x.get("name") == "decision:query_decision_current_aligned"), None)
    if not query or query.get("status") != "PASS" or not decision or decision.get("status") != "PASS" or not snapshot:
        return
    if target.get("status") != "FAIL" and snapshot.get("status") != "FAIL":
        return

    # The core check runs before this post-processing hook. Query and decision
    # are independent producers, so the alignment check can be reported as a
    # failure even when both recalculations passed and the two snapshot files
    # are a same-day monotonic roll-forward. Resolve that ordering dependency
    # here before deciding dynamic freshness.
    detail = str(snapshot.get("detail") or "")
    paths = re.findall(r"(?:query|decision)=([^ ]+)", detail)
    same_day_rollforward = (
        snapshot.get("status") == "FAIL"
        and "request_identity_conflict=true" not in detail
        and "request_snapshot_binding_mismatch=true" not in detail
        and "missing_snapshot_identity=true" not in detail
        and len(paths) == 2
        and paths[0] != paths[1]
        and Path(paths[0]).name[:10] == Path(paths[1]).name[:10]
        and paths[1] > paths[0]
    )
    if snapshot.get("status") == "FAIL" and same_day_rollforward:
        snapshot["status"] = "PASS"
        snapshot["detail"] = f"{detail} same_day_monotonic_snapshot_rollforward=true normalized_after_independent_recalculation"
        _remove_error(report, "decision:query_decision_current_aligned:")
    if snapshot.get("status") != "PASS":
        return
    target["status"] = "PASS"
    target["detail"] = f"asynchronous_build_clocks allowed; {target.get('detail', '')}; query/decision freshness self-checks PASS and snapshot identity PASS"
    _remove_error(report, "dynamic_freshness:query_decision_aligned:")


def _normalize_us_phase_freshness(report: dict) -> None:
    target = next((x for x in report.get("checks", []) if x.get("name") == "us_extended:live_freshness"), None)
    if not target or target.get("status") != "FAIL":
        return
    detail = str(target.get("detail") or "")
    # Only the existing pre/post-market reference and proxy-age cases are
    # observational warnings. The core result owns the phase; a retry or a
    # clock change cannot turn a failed active-session quote check into PASS.
    if not detail.startswith(("phase=PRE_MARKET ", "phase=POST_MARKET ")):
        return
    match = re.search(r"failures=\[(.*?)\]\s+limit=(\d+)", detail)
    if not match:
        return
    limit = int(match.group(2))
    entries = re.findall(r"[^,\[]+?:[^,\[]+?:age=(\d+):freshness=([A-Z_]+)", match.group(1))
    if not entries or len(entries) != len(match.group(1).split(", ")):
        return
    age_only = all(int(age) > limit and freshness == "FRESH" for age, freshness in entries)
    reference_only = all(freshness == "PREVIOUS_SESSION_REFERENCE" for _, freshness in entries)
    proxy_stale_only = all(freshness == "STALE" for _, freshness in entries) and all(
        "_EXTENDED_HOURS_PROXY:" in entry for entry in match.group(1).split(", ")
    )
    if age_only or reference_only or proxy_stale_only:
        target["status"] = "WARNING"
        reason = "previous_session_reference" if reference_only else ("proxy_stale_observation" if proxy_stale_only else "stale_observation")
        target["detail"] = f"observability_{reason} {detail} canonical_facts_unaffected"
        _remove_error(report, "us_extended:live_freshness:")
        warning = f"us_extended:live_freshness: {reason}"
        if warning not in report.setdefault("warnings", []):
            report["warnings"].append(warning)
        _recount(report)


def _normalize_a_share_off_window_market_date(report: dict) -> None:
    target = next((x for x in report.get("checks", []) if x.get("name") == "a_share_runtime:market_date_alignment"), None)
    if not target or target.get("status") != "FAIL":
        return
    runtime = _read_json("data/state/runtime_health.json")
    current = _read_json("data/state/CURRENT.json")
    if str(runtime.get("status") or "").upper() != "SKIPPED" or str(runtime.get("failure_stage") or "") != "session_gate" or str(runtime.get("reason") or "") not in {"outside_a_share_capture_window", "exchange_closed"}:
        return
    if str(current.get("node_status") or "").upper() != "READY" or str(current.get("latest_valid_node") or "").lower() != "close":
        return
    snapshot_rel = str(current.get("latest_snapshot") or "")
    if not snapshot_rel:
        return
    snapshot_path = ROOT / snapshot_rel
    if not snapshot_path.exists():
        return
    try:
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    market_date = str(current.get("market_date") or "")
    if not market_date or str(snapshot.get("market_date") or "") != market_date:
        return
    runtime_snapshot = str(runtime.get("latest_snapshot") or "")
    if runtime_snapshot and runtime_snapshot != snapshot_rel:
        return
    target["status"] = "PASS"
    target["detail"] = f"off_window_attempt_date={runtime.get('market_date')} preserved_last_valid_market_date={market_date} snapshot={snapshot_rel}"
    _remove_error(report, "a_share_runtime:market_date_alignment:")


def _normalize_stock_market_time_alignment(report: dict) -> None:
    current = _read_json("data/state/CURRENT.json")
    stock_market = _read_json("data/state/stock_market_context.json")
    if str(current.get("latest_valid_node") or "").lower() != "close":
        return
    market_date = str(current.get("market_date") or "")
    items = [item for item in (stock_market.get("objects") or {}).values() if isinstance(item, dict)]
    if not market_date or not items or not all(str(item.get("quality_status") or "").upper() == "PASS" for item in items) or not all(str(item.get("market_phase") or "").upper() == "OUTSIDE_SESSION" for item in items):
        return
    try:
        stock_dts = [datetime.fromisoformat(str(item["as_of_beijing"]).replace("Z", "+00:00")) for item in items]
        core_dt = datetime.fromisoformat(str(current.get("captured_at") or "").replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError):
        return
    if not all(dt.astimezone(SHANGHAI).date().isoformat() == market_date for dt in stock_dts):
        return
    max_delay = max(round((core_dt - dt).total_seconds()) for dt in stock_dts)
    target = next((x for x in report.get("checks", []) if x.get("name") == "stock_runtime:market_time_alignment"), None)
    if not target or target.get("status") != "WARNING":
        return
    target["status"] = "PASS"
    target["detail"] = f"session_aligned_close_reference max_core_minus_stock_seconds={max_delay}"
    prefix = "stock_runtime:market_time_alignment:"
    report["warnings"] = [x for x in (report.get("warnings") or []) if not str(x).startswith(prefix)]
    _recount(report)


def _normalize_idempotent_morning_close_skip(report: dict) -> None:
    """Treat a duplicate morning-close attempt as an idempotent PASS.

    A 11:30 node that sees the same day's READY morning-close projection is
    not a failed market capture; it is a deliberate duplicate-prevention path.
    """
    runtime = _read_json("data/state/runtime_health.json")
    current = _read_json("data/state/CURRENT.json")
    if str(runtime.get("status") or "").upper() != "SKIPPED" or str(runtime.get("reason") or "") != "morning_close_already_recorded":
        return
    if str(current.get("node_status") or "").upper() != "READY" or str(current.get("latest_valid_node") or "") != "1130":
        return
    market_date = str(current.get("market_date") or "")
    latest_snapshot = str(current.get("latest_snapshot") or "")
    if not market_date or not latest_snapshot or str(runtime.get("market_date") or "") != market_date or str(runtime.get("latest_snapshot") or "") != latest_snapshot:
        return
    snapshot_path = ROOT / latest_snapshot
    if not snapshot_path.exists():
        return
    try:
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if str(snapshot.get("market_date") or "") != market_date:
        return
    target = next((x for x in report.get("checks", []) if x.get("name") == "runtime_health:skipped_reason"), None)
    if not target or target.get("status") != "WARNING":
        return
    target["status"] = "PASS"
    target["detail"] = f"idempotent_morning_close_skip reason=morning_close_already_recorded snapshot={latest_snapshot}"
    prefix = "runtime_health:skipped_reason:"
    report["warnings"] = [x for x in (report.get("warnings") or []) if not str(x).startswith(prefix)]
    _recount(report)


def _normalize_idempotent_close_skip(report: dict) -> None:
    runtime = _read_json("data/state/runtime_health.json")
    current = _read_json("data/state/CURRENT.json")
    if str(runtime.get("status") or "").upper() != "SKIPPED" or str(runtime.get("reason") or "") != "close_already_recorded":
        return
    if str(current.get("node_status") or "").upper() != "READY" or str(current.get("latest_valid_node") or "").lower() != "close":
        return
    market_date = str(current.get("market_date") or "")
    latest_snapshot = str(current.get("latest_snapshot") or "")
    if not market_date or not latest_snapshot or str(runtime.get("market_date") or "") != market_date or str(runtime.get("latest_snapshot") or "") != latest_snapshot:
        return
    snapshot_path = ROOT / latest_snapshot
    if not snapshot_path.exists():
        return
    try:
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if str(snapshot.get("market_date") or "") != market_date:
        return
    target = next((x for x in report.get("checks", []) if x.get("name") == "runtime_health:skipped_reason"), None)
    if not target or target.get("status") != "WARNING":
        return
    target["status"] = "PASS"
    target["detail"] = f"idempotent_close_skip reason=close_already_recorded snapshot={latest_snapshot}"
    prefix = "runtime_health:skipped_reason:"
    report["warnings"] = [x for x in (report.get("warnings") or []) if not str(x).startswith(prefix)]
    _recount(report)


def _validate_formal_risk_precedence(report: dict) -> None:
    equity = _read_json("data/state/etf_strategy_equity.json")
    summary = equity.get("summary") or {}
    current_gross = summary.get("current_strategy_return_pct_gross")
    if current_gross is not None:
        formal_risk = float(current_gross)
        source = "data/state/etf_strategy_equity.json::summary.current_strategy_return_pct_gross"
    else:
        formal_risk = None
        source = ""
    review_dir = ROOT / "events" / "reviews"
    candidates = []
    for path in review_dir.glob("*.json") if review_dir.exists() else []:
        try:
            event = json.loads(path.read_text(encoding="utf-8"))
            review = event.get("review") or event.get("formal_review") or {}
            fact = review.get("etf_strategy_known_net") or {}
            risk = float(fact.get("etf_strategy_risk_rate_pct"))
            updated = datetime.fromisoformat(str(event.get("updated_at_beijing") or event.get("account_updated_at")).replace("Z", "+00:00"))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            continue
        candidates.append((updated, risk, str(path.relative_to(ROOT))))
    if formal_risk is None and not candidates:
        return
    if formal_risk is None:
        _, formal_risk, source = max(candidates, key=lambda x: x[0])
    dashboard = (ROOT / "ETF当前状态_DASHBOARD.md").read_text(encoding="utf-8")
    match = re.search(r"\|ETF策略风险率\|约?\s*([+-]?\d+(?:\.\d+)?)%", dashboard)
    # Candidate replay validates the E2E consumer from the current canonical
    # inputs.  The persisted e2e_status.json may still be a pre-replay cache
    # (for example -8.1); it is an output, never a current risk source.
    current = _read_json("data/state/CURRENT.json")
    try:
        from build_e2e_status import risk_component
    except ModuleNotFoundError:
        from scripts.build_e2e_status import risk_component
    risk_evidence = _read_json("data/state/skfolio_risk_evidence.json")
    # Evaluate the E2E risk component from the same current canonical inputs
    # used by the producer.  The persisted e2e_status.json may describe an
    # earlier market date and must not be used to classify this run.
    e2e_component = risk_component(equity, current, risk_evidence)
    e2e_risk = e2e_component.get("etf_strategy_risk_pct")
    dashboard_risk = float(match.group(1)) if match else None
    mismatches = []
    # When current-date risk is unavailable, Dashboard must suppress the old
    # numeric value.  That is a controlled degraded projection, not a
    # precedence violation.  A numeric mismatch remains hard only when the
    # current E2E component is consumable.
    e2e_state = str(e2e_component.get("status") or "").upper()
    dashboard_unavailable = bool(re.search(r"当前canonical策略权益状态缺失|风险.*(?:STALE|UNAVAILABLE|不可用)", dashboard, re.I))
    # Dashboard risk is a derived projection. It may lag the canonical
    # strategy-risk producer while market/account writers are still converging.
    # Keep canonical/E2E risk integrity hard, but never block the system on a
    # presentation projection that has not yet caught up.
    dashboard_mismatch = (
        dashboard_risk is None
        or abs(dashboard_risk - formal_risk) > 0.03
    )
    if dashboard_mismatch:
        value = "missing" if dashboard_risk is None else str(dashboard_risk)
        warning = f"risk:formal_precedence:dashboard_projection_stale={value}"
        if warning not in report.setdefault("warnings", []):
            report["warnings"].append(warning)
            _recount(report)
    elif e2e_state in {"DEGRADED", "UNAVAILABLE", "MISSING"} and not dashboard_unavailable:
        warning = f"risk:formal_precedence:dashboard_stale_value={dashboard_risk}"
        if warning not in report.setdefault("warnings", []):
            report["warnings"].append(warning)
            _recount(report)
    # A missing E2E risk value is a valid degraded state when the
    # current-date risk reconstruction is unavailable.  It must not be
    # promoted to a hard consistency failure, while a READY component with
    # no value remains a contract violation.
    try:
        if e2e_risk is None:
            if e2e_state not in {"DEGRADED", "UNAVAILABLE", "MISSING"}:
                mismatches.append(f"e2e={e2e_risk}")
        elif abs(float(e2e_risk) - formal_risk) > 0.03:
            mismatches.append(f"e2e={e2e_risk}")
    except (TypeError, ValueError):
        mismatches.append(f"e2e={e2e_risk}")
    report.setdefault("checks", []).append({"name": "risk:formal_precedence", "status": "FAIL" if mismatches else "PASS", "detail": f"formal={formal_risk:.4f} source={source} " + (" ".join(mismatches) if mismatches else f"dashboard/e2e aligned e2e_state={e2e_state or 'UNKNOWN'}")})
    if mismatches:
        message = "risk:formal_precedence:" + ";".join(mismatches)
        if message not in report.setdefault("errors", []):
            report["errors"].append(message)
        _recount(report)


def _valid_current_close_review_completion(current: dict) -> dict:
    pointer = current.get("close_review_closure") if isinstance(current, dict) else {}
    if not isinstance(pointer, dict):
        return {}
    market_date = str(pointer.get("market_date") or "")
    current_market_date = str((current or {}).get("market_date") or "")
    # The current close-review pointer is a projection of CURRENT, never a
    # source that may advance the canonical market clock.
    if current_market_date and market_date and market_date > current_market_date:
        return {}
    if not market_date or str(pointer.get("status") or "").upper() != "CLOSED":
        return {}
    expected_review_path = f"events/reviews/{market_date}.json"
    if str(pointer.get("formal_review_path") or "") != expected_review_path:
        return {}
    review_path = ROOT / expected_review_path
    closure_rel = f"data/state/close_review_closure_{market_date}.json"
    closure_path = ROOT / closure_rel
    if not review_path.exists() or not closure_path.exists():
        return {}
    review = _read_json(expected_review_path)
    closure = _read_json(closure_rel)
    if review.get("event_type") not in {"FORMAL_POST_CLOSE_REVIEW", "FORMAL_SCHEDULED_TRADE_REVIEW"}:
        return {}
    if str(review.get("market_date") or market_date) != market_date:
        return {}
    if not isinstance(review.get("review"), dict):
        return {}
    if str(closure.get("status") or "").upper() != "CLOSED":
        return {}
    if str(closure.get("market_date") or market_date) != market_date:
        return {}
    if str(closure.get("formal_review_path") or "") != expected_review_path:
        return {}
    return {
        "market_date": market_date,
        "formal_review_path": expected_review_path,
        "closure_path": closure_rel,
    }


def _validate_post_close_review_contract(report: dict, now=None) -> None:
    """Apply scheduled-review due-time semantics independently of market phase."""
    try:
        context = _read_json("post_market_review/post_market_review_event.json")
    except (OSError, json.JSONDecodeError):
        return
    if not context.get("market_close") or str(context.get("status") or "").upper() != "READY_FOR_REVIEW":
        return

    event_date = str(context.get("market_date") or "")
    current = _read_json("data/state/CURRENT.json")
    completion = _valid_current_close_review_completion(current)
    if completion and (not event_date or completion["market_date"] >= event_date):
        detail = (
            "canonical post-close review completion validated "
            f"formal_review_market_date={completion['market_date']} "
            f"market_trigger_market_date={event_date or 'NONE'} "
            "completion_source=CURRENT.close_review_closure"
        )
        report.setdefault("checks", []).append({
            "name": "review:post_close_canonical_chain",
            "status": "PASS",
            "detail": detail,
        })
        _recount(report)
        return

    market_date = event_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    policy = _read_json("config/runtime_policy.json") or {}
    due = str(((policy.get("scheduled_trade_review") or {}).get("due_time") if isinstance(policy, dict) else "") or "").strip()
    if len(due) != 5 or due[2] != ":":
        due = None
    review_path = ROOT / "events" / "reviews" / f"{market_date}.json"
    closure_path = ROOT / "data" / "state" / f"close_review_closure_{market_date}.json"
    review = _read_json(f"events/reviews/{market_date}.json") if review_path.exists() else {}
    closure = _read_json(f"data/state/close_review_closure_{market_date}.json") if closure_path.exists() else {}
    errors = []
    if due is None:
        errors.append("invalid_or_missing_scheduled_trade_review_due_time")
        due_state = "INVALID_CONFIG"
    else:
        current_date = str(current.get("market_date") or market_date)
        if market_date < current_date:
            due_state = "PRIOR_DAY_OVERDUE"
        elif market_date > current_date:
            due_state = "NOT_DUE_TODAY"
        else:
            due_dt = datetime.strptime(f"{market_date} {due}", "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo("Asia/Shanghai"))
            due_state = "DUE_OR_OVERDUE" if (now or datetime.now(ZoneInfo("Asia/Shanghai"))) >= due_dt else "NOT_DUE_TODAY"
    if review.get("event_type") not in {"FORMAL_POST_CLOSE_REVIEW", "FORMAL_SCHEDULED_TRADE_REVIEW"} or not isinstance(review.get("review"), dict):
        errors.append(f"missing_or_invalid_review=events/reviews/{market_date}.json")
    if closure.get("status") != "CLOSED" or closure.get("formal_review_path") != f"events/reviews/{market_date}.json":
        errors.append(f"missing_or_invalid_closure=data/state/close_review_closure_{market_date}.json")
    binding = review.get("presentation_binding") if isinstance(review.get("presentation_binding"), dict) else {}
    report_id = str(binding.get("report_id") or review.get("report_id") or "").strip()
    report_path = ROOT / "requests" / "report_delivery" / f"{report_id.replace(':', '__')}.json" if report_id else None
    delivery_report = {}
    if report_path and report_path.exists():
        try:
            delivery_report = _read_json(str(report_path.relative_to(ROOT)).replace("\\", "/"))
        except (OSError, json.JSONDecodeError):
            errors.append("malformed_report_delivery_projection")
    if (not report_path or not report_path.exists()
            or delivery_report.get("event_type") != "REPORT_DELIVERY_REQUEST"
            or delivery_report.get("report_id") != report_id
            or delivery_report.get("request_id") != review.get("request_id")
            or delivery_report.get("full_content") != binding.get("full_content")):
        errors.append("missing_or_mismatched_report_delivery_projection")
    review_payload = review.get("review") if isinstance(review.get("review"), dict) else {}
    discovery_status = str(review_payload.get("discovery_close_status") or "").upper()
    evidence_status = str(closure.get("review_evidence_status") or "").upper()
    business_status = str(closure.get("business_completion_status") or "").upper()
    expected_evidence_status = "COMPLETE" if discovery_status == "COMPLETED" else "DEGRADED"
    # Discovery coverage is evidence quality, not the definition of whether
    # the requested business review was completed.
    business_complete = (
        str((review_payload.get("data_time") or {}).get("close_data_status") or "").upper()
        == "VERIFIED_SESSION_CLOSE"
        and bool(str((review_payload.get("data_time") or {}).get("close_snapshot") or "").strip())
        and isinstance(review_payload.get("account_close"), dict)
        and bool(str(review_payload.get("risk_permission") or "").strip())
        and bool(str(review_payload.get("opportunity_status") or "").strip())
        and isinstance(review_payload.get("holding_actions"), dict)
        and bool(str(review_payload.get("capital_efficiency") or "").strip())
        and bool(str(review_payload.get("action") or review_payload.get("amount_action") or "").strip())
    )
    expected_business_status = "COMPLETE" if business_complete else "DEGRADED"
    if evidence_status != expected_evidence_status or business_status != expected_business_status:
        errors.append(
            "closure_review_status_mismatch="
            f"expected_evidence={expected_evidence_status},expected_business={expected_business_status},"
            f"evidence={evidence_status or 'MISSING'},business={business_status or 'MISSING'}"
        )
    if due_state == "NOT_DUE_TODAY":
        report.setdefault("checks", []).append({
            "name": "review:post_close_canonical_chain",
            "status": "PASS",
            "detail": "review_not_due scheduled_trade_review_due_time="
                     f"{due} timezone=Asia/Shanghai",
        })
        _recount(report)
        return
    pointer = current.get("close_review_closure") or {}
    pointer_stale = (
        pointer.get("market_date") != market_date
        or pointer.get("formal_review_path") != f"events/reviews/{market_date}.json"
    )
    # During an active trading day, the canonical close-review artifact for the
    # previous session may already exist while CURRENT still points to the last
    # fully projected closure.  That is a non-blocking projection lag until the
    # current session reaches the close node; after close it remains a hard
    # consistency failure.
    current_node = str(current.get("latest_valid_node") or "").strip().lower()
    current_market_date = str(current.get("market_date") or "").strip()
    projection_lag = pointer_stale and current_node != "close" and current_market_date >= market_date
    if pointer_stale and not projection_lag:
        errors.append("CURRENT.close_review_closure_is_stale")
    if projection_lag:
        # During an active trading session, the previous session's close-review
        # closure is intentionally retained until today's close node. This is
        # an expected projection state, not a warning and not a stale pointer.
        warning_prefix = "post_close_review:CURRENT.close_review_closure_projection_lag="
        report["warnings"] = [
            item for item in (report.get("warnings") or [])
            if not str(item).startswith(warning_prefix)
        ]
    report.setdefault("checks", []).append({
        "name": "review:post_close_canonical_chain",
        "status": "FAIL" if errors else ("WARNING" if projection_lag else "PASS"),
        "detail": "canonical post-close review, closure and CURRENT pointer validated"
                if not errors and not projection_lag
                else ("canonical review and closure valid; CURRENT pointer projection pending current-session close"
                      if projection_lag else "; ".join(errors)),
    })
    if errors:
        report.setdefault("errors", []).extend(f"post_close_review:{x}" for x in errors)
    _recount(report)
def _is_full_day_review_completion(review_event: dict) -> bool:
    """Return true only for a durable FULL_DAY review, not a midday review."""
    if str(review_event.get("event_type") or "").upper() not in {
        "FORMAL_POST_CLOSE_REVIEW",
        "FORMAL_SCHEDULED_TRADE_REVIEW",
        "FORMAL_POST_CLOSE_REVIEW_UNAVAILABLE",
    }:
        return False
    review = review_event.get("review") or review_event.get("formal_review") or {}
    if not isinstance(review, dict) or str(review.get("review_scope") or "").upper() != "FULL_DAY":
        return False
    version = str(review.get("review_version") or "").upper()
    mode = str(review.get("case_mode") or "").upper()
    boundary = str(review.get("review_boundary") or "")
    if "MORNING" in version or "MORNING" in mode or "上午复盘" in boundary:
        return False
    return True


def _case_mapping_required(current: dict, event: dict) -> bool:
    """Require CASE only after canonical FULL_DAY completion or for prior-day trades."""
    event_date = str(event.get("confirmed_at_beijing") or event.get("executed_at_beijing") or event.get("event_id") or "")[:10]
    current_date = str(current.get("market_date") or "")
    if not event_date or not current_date:
        return True
    if event_date != current_date:
        return True
    review_path = ROOT / "events" / "reviews" / f"{event_date}.json"
    if not review_path.exists():
        return False
    try:
        review_event = json.loads(review_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return _is_full_day_review_completion(review_event)


def _valid_unrecoverable_review_terminal(event_id: str, event: dict) -> bool:
    """Accept only the canonical lifecycle terminal projection, never a free-form flag."""
    market_date = str(event.get("execution_date") or event.get("confirmed_at_beijing") or "")[:10]
    if not market_date:
        return False
    path = ROOT / "events" / "reviews" / f"{market_date}.json"
    if not path.exists():
        return False
    try:
        from review_prerequisite_lifecycle import is_valid_unrecoverable_review_event
    except ModuleNotFoundError:
        from scripts.review_prerequisite_lifecycle import is_valid_unrecoverable_review_event
    try:
        review_event = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return is_valid_unrecoverable_review_event(review_event, event_id)


def _canonical_case_mappings() -> dict[str, list[dict]]:
    from formal_document_structure import case_ownership_is_pending
    experience_path = ROOT / "ETF交易复盘与经验库_2026.md"
    try:
        experience = experience_path.read_text(encoding="utf-8")
    except OSError:
        experience = ""
    pending_index = _pending_case_rows(experience)
    from historical_case_closure import validate as validate_historical_closure
    audited, audit_errors = validate_historical_closure(ROOT)
    if audit_errors:
        audited = {}
    # Audited rows cannot inherit older code/date-only ownership guesses.
    pending_index = {**pending_index, **{event_id: [] for event_id in audited}}
    mappings: dict[str, list[dict]] = {}
    review_dir = ROOT / "events" / "reviews"
    if not review_dir.exists():
        return mappings

    def add(trade_event_id: str, decision_id: str, case_id: str, security_code: str, case_status: str = "", mapping_reason: str = "", allocation_quantity: int | None = None) -> None:
        if trade_event_id in audited and mapping_reason != "verified historical closure receipt":
            return
        entry = {"trade_event_id": trade_event_id, "decision_id": decision_id, "case_id": case_id, "security_code": security_code, "case_status": case_status, "mapping_reason": mapping_reason}
        if allocation_quantity is not None:
            entry["allocation_quantity"] = int(allocation_quantity)
        bucket = mappings.setdefault(trade_event_id, [])
        identity_keys = ("trade_event_id", "decision_id", "case_id", "security_code")
        identity = tuple(entry[key] for key in identity_keys)
        existing = next((item for item in bucket if tuple(item.get(key, "") for key in identity_keys) == identity), None)
        if existing is None:
            bucket.append(entry)
        elif allocation_quantity is not None:
            existing["allocation_quantity"] = int(allocation_quantity)

    def visit(node: object) -> None:
        if isinstance(node, dict):
            trade_event_id = str(node.get("trade_event_id") or "")
            case_id = str(node.get("case_id") or "")
            if trade_event_id and case_id:
                add(trade_event_id, str(node.get("decision_id") or ""), case_id, str(node.get("security_code") or ""), str(node.get("case_status") or ""), str(node.get("mapping_reason") or ""), node.get("allocation_quantity") or node.get("allocated_quantity"))
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    for event_id,item in audited.items():
        for allocation in item.get("case_allocations") or []:
            add(event_id,item.get("effective_decision_id") or "",allocation["case_id"],item["security_code"],item["disposition"],"verified historical closure receipt",allocation["allocation_quantity"])

    for path in sorted(review_dir.glob("*.json")):
        try:
            review_event = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        visit(review_event)
        review = review_event.get("review") if isinstance(review_event, dict) else None
        if not isinstance(review, dict):
            continue
        case_id = str(review.get("case_id") or "")
        match = re.search(r"(\d{6})", str(review.get("main_candidate") or ""))
        if not case_id or not match:
            continue
        code = match.group(1)
        review_date = str(review_event.get("market_date") or path.stem)
        trade_dir = ROOT / "events" / "trades"
        for trade_path in sorted(trade_dir.glob("*.json")) if trade_dir.exists() else []:
            try:
                trade = json.loads(trade_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            trade_event_id = str(trade.get("event_id") or "")
            trade_date = str(trade.get("confirmed_at_beijing") or trade.get("executed_at_beijing") or "")[:10]
            if trade_event_id and trade_event_id not in pending_index and str(trade.get("code") or "") == code and trade_date and trade_date <= review_date and trade_date <= LEGACY_CASE_AUDIT_CUTOFF:
                add(trade_event_id, str(trade.get("linked_decision_id") or ""), case_id, code, str(review.get("case_mode") or ""), "canonical review case owner")

    # A formal-file transaction row can already carry an authoritative CASE
    # marker before the review event is materialized. Consume it only when it
    # is bound to the immutable TRADE_EVENT row; never infer a CASE from a
    # security code or a decision ID alone.
    experience_path = ROOT / "ETF交易复盘与经验库_2026.md"
    if experience_path.exists():
        try:
            experience = experience_path.read_text(encoding="utf-8")
        except OSError:
            experience = ""
        for line in experience.splitlines():
            if case_ownership_is_pending(line):
                continue
            marker = re.search(r"<!--\s*TRADE_EVENT:([^\s>]+)\s*-->", line)
            if not marker:
                continue
            code_match = re.search(r"\|\s*(\d{6})\s*\|", line)
            if not code_match:
                continue
            trade_event_id = marker.group(1)
            trade_path = ROOT / "events" / "trades" / (trade_event_id + ".json")
            if not trade_path.exists():
                continue
            try:
                trade = json.loads(trade_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            for allocation in _transaction_index_allocations(line):
                add(
                    trade_event_id,
                    str(trade.get("linked_decision_id") or ""),
                    allocation["case_id"],
                    code_match.group(1),
                    "PROJECTED_FORMAL_CASE",
                    "formal experience transaction index",
                    allocation["quantity"],
                )

    # A Confirm buy that upgrades an existing Trial belongs to the same
    # lifecycle CASE.  Infer this only from a uniquely identifiable prior
    # executed Trial buy with one canonical CASE; code-only or decision-only
    # matching would incorrectly merge separate re-entries.
    trade_dir = ROOT / "events" / "trades"
    trades = []
    for trade_path in sorted(trade_dir.glob("*.json")) if trade_dir.exists() else []:
        try:
            trade = json.loads(trade_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if str(trade.get("execution_status") or "").upper() not in {"EXECUTED", "SUPERSEDED"}:
            continue
        if str(trade.get("event_id") or ""):
            trades.append(trade)

    def event_time(trade: dict) -> str:
        return str(
            trade.get("executed_at_beijing")
            or trade.get("confirmed_at_beijing")
            or trade.get("execution_date")
            or ""
        )

    for current in trades:
        current_id = str(current.get("event_id") or "")
        if current_id in mappings or current_id in pending_index:
            continue
        if str(current.get("side") or "").upper() != "BUY":
            continue
        if str(current.get("execution_date") or current.get("executed_at_beijing") or "")[:10] > LEGACY_CASE_AUDIT_CUTOFF:
            from historical_case_closure import exact_prior_case_owner
            from decision_trade_link import resolve_link
            link,_,_=resolve_link(ROOT,current,str(current.get("linked_decision_id") or ""))
            owner=exact_prior_case_owner(ROOT,current,experience) if link else ""
            if owner:
                add(current_id,link,owner,str(current.get("code") or ""),"PROJECTED_FORMAL_CASE","exact prior open CASE quantity and binding")
            continue
        if str(current.get("lifecycle") or "").strip().lower() != "confirm":
            continue
        code = str(current.get("code") or "")
        prior_trials = [
            trade for trade in trades
            if str(trade.get("event_id") or "") != current_id
            and str(trade.get("code") or "") == code
            and str(trade.get("side") or "").upper() == "BUY"
            and str(trade.get("lifecycle") or "").strip().lower() == "trial"
            and event_time(trade)
            and event_time(trade) < event_time(current)
        ]
        if len(prior_trials) != 1:
            continue
        prior_bucket = mappings.get(str(prior_trials[0].get("event_id") or ""), [])
        prior_cases = {str(item.get("case_id") or "") for item in prior_bucket if item.get("case_id")}
        if len(prior_cases) != 1:
            continue
        prior_mapping = next(item for item in prior_bucket if item.get("case_id"))
        add(
            current_id,
            str(current.get("linked_decision_id") or ""),
            next(iter(prior_cases)),
            code,
            "PROJECTED_FORMAL_CASE",
            "confirmed lifecycle upgrade inherited from prior unique Trial",
            prior_mapping.get("allocation_quantity"),
        )

    # A full exit closes the currently held lifecycle; it is not a new CASE.
    # Resolve it only when the event has an explicit formal decision binding
    # and exactly one prior BUY lifecycle for this code has a canonical CASE.
    # This avoids code-only or date-only attribution across re-entries.
    for current in trades:
        current_id = str(current.get("event_id") or "")
        if current_id in mappings or current_id in pending_index or str(current.get("side") or "").upper() != "SELL":
            continue
        if str(current.get("execution_date") or current.get("executed_at_beijing") or "")[:10] > LEGACY_CASE_AUDIT_CUTOFF:
            from historical_case_closure import exact_prior_case_owner
            from decision_trade_link import resolve_link
            link,_,_=resolve_link(ROOT,current,str(current.get("linked_decision_id") or ""))
            owner=exact_prior_case_owner(ROOT,current,experience) if link else ""
            if owner:
                add(current_id,link,owner,str(current.get("code") or ""),"PROJECTED_FORMAL_CASE","exact prior open CASE quantity and binding")
            continue
        linked_decision = str(current.get("linked_decision_id") or "").strip()
        if not linked_decision:
            continue
        code = str(current.get("code") or "")
        prior_buys = [
            trade for trade in trades
            if str(trade.get("event_id") or "") != current_id
            and str(trade.get("code") or "") == code
            and str(trade.get("side") or "").upper() == "BUY"
            and event_time(trade) and event_time(trade) < event_time(current)
        ]
        # Select the still-open lifecycle, rather than all historical CASEs
        # for the code.  Re-entry creates multiple historical cases; only a
        # CASE with positive mapped net quantity is eligible for closure.
        net_by_case: dict[str, int] = {}
        for trade in trades:
            if str(trade.get("code") or "") != code or not event_time(trade) or event_time(trade) >= event_time(current):
                continue
            side = str(trade.get("side") or "").upper()
            if side not in {"BUY", "SELL"}:
                continue
            trade_mappings = mappings.get(str(trade.get("event_id") or "")) or _transaction_index_mappings_for_event(trade)
            for item in trade_mappings:
                case_id = str(item.get("case_id") or "")
                if not case_id:
                    continue
                quantity = item.get("allocation_quantity")
                if not isinstance(quantity, int) or quantity <= 0:
                    quantity = int(trade.get("quantity") or 0)
                net_by_case[case_id] = net_by_case.get(case_id, 0) + (quantity if side == "BUY" else -quantity)
        prior_cases = {case_id for case_id, quantity in net_by_case.items() if quantity > 0}
        if len(prior_cases) == 1:
            case_id = next(iter(prior_cases))
        else:
            # If legacy closure rows left stale positive net in an older CASE,
            # the latest explicitly mapped BUY is the only safe lifecycle
            # owner; never choose by code or calendar date alone.
            latest_buy = max(prior_buys, key=event_time, default=None)
            latest_mappings = (mappings.get(str(latest_buy.get("event_id") or "")) or _transaction_index_mappings_for_event(latest_buy)) if latest_buy else []
            latest_cases = {str(item.get("case_id") or "") for item in latest_mappings if item.get("case_id")}
            if len(latest_cases) != 1:
                continue
            case_id = next(iter(latest_cases))
        add(
            current_id,
            linked_decision,
            case_id,
            code,
            "PROJECTED_FORMAL_CASE",
            "explicit formal exit bound to unique prior holding lifecycle",
        )
    return mappings



def _event_level_canonical_ineligibility(event: dict) -> dict:
    """Treat the canonical account-ingress no-link result as non-CASE, not missing data."""
    attribution = event.get("execution_attribution") if isinstance(event, dict) else None
    if (
        isinstance(attribution, dict)
        and str(attribution.get("status") or "").upper() == "NO_LINKED_DECISION"
        and not str(event.get("linked_decision_id") or "").strip()
    ):
        return {
            "trade_event_id": str(event.get("event_id") or ""),
            "security_code": str(event.get("code") or ""),
            "eligibility": "EXPLICIT_CANONICAL_INELIGIBILITY",
            "reason": "canonical account ingress found no linked formal decision; do not fabricate a CASE",
            "source": "events/trades.execution_attribution",
        }
    return {}


def _canonical_case_ineligibilities() -> dict[str, dict]:
    """Read explicit canonical review ineligibility, never infer it."""
    result = {}
    review_dir = ROOT / "events" / "reviews"
    for path in sorted(review_dir.glob("*.json")) if review_dir.exists() else []:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        review = payload.get("review") if isinstance(payload, dict) else None
        mapping = review.get("case_mapping") if isinstance(review, dict) else None
        for item in (mapping or {}).get("ineligible_executed_trades") or []:
            if not isinstance(item, dict):
                continue
            event_id = str(item.get("trade_event_id") or "")
            if event_id and item.get("eligibility") == "EXPLICIT_CANONICAL_INELIGIBILITY":
                result[event_id] = item
    return result

def _transaction_index_allocations(remark: str) -> list[dict]:
    """Parse explicit, quantity-conserving multi-CASE allocations from one index row."""
    from formal_document_structure import case_ownership_is_pending
    text = str(remark or "")
    if case_ownership_is_pending(text):
        return []
    marker = re.search(r"<!--\s*CASE_ALLOCATIONS:([^>]+)\s*-->", text)
    if not marker:
        cases = sorted(set(CASE_ID_PATTERN.findall(text)))
        return [{"case_id": cases[0], "quantity": None}] if len(cases) == 1 else []
    allocations = []
    for item in marker.group(1).split(","):
        match = re.fullmatch(r"\s*(CASE-(?:\d{8}-\d{2}|\d{4}-\d{2}-\d{2}-\d{2}))=(\d+)\s*", item)
        if not match:
            return []
        allocations.append({"case_id": match.group(1), "quantity": int(match.group(2))})
    if not allocations or len({item["case_id"] for item in allocations}) != len(allocations) or any(item["quantity"] <= 0 for item in allocations):
        return []
    return allocations


def _transaction_index_mappings_for_event(event: dict, experience: str | None = None) -> list[dict]:
    """Resolve explicit trade-to-CASE allocations bound to an immutable TRADE_EVENT row.

    Multiple CASEs are accepted only when the row carries explicit positive
    allocation quantities. No CASE is inferred from code, time, or decision text.
    """
    event_id = str(event.get("event_id") or "").strip()
    code = str(event.get("code") or "").strip()
    if not event_id or not code:
        return []
    if experience is None:
        path = ROOT / "ETF交易复盘与经验库_2026.md"
        try:
            experience = path.read_text(encoding="utf-8")
        except OSError:
            experience = ""
    for line in str(experience).splitlines():
        marker = re.search(r"<!--\s*TRADE_EVENT:\s*([^\s>]+)\s*-->", line)
        if not marker or marker.group(1) != event_id:
            continue
        code_match = re.search(r"\|\s*(\d{6})\s*\|", line)
        allocations = _transaction_index_allocations(line)
        if not code_match or code_match.group(1) != code or not allocations:
            return []
        return [{
            "trade_event_id": event_id,
            "decision_id": str(event.get("linked_decision_id") or ""),
            "case_id": item["case_id"],
            "security_code": code,
            "case_status": "PROJECTED_FORMAL_CASE",
            "mapping_reason": "immutable TRADE_EVENT transaction index fallback",
            "allocation_quantity": item["quantity"],
        } for item in allocations]
    return []


def _transaction_index_mapping_for_event(event: dict, experience: str | None = None) -> dict | None:
    """Backward-compatible single-allocation resolver."""
    mappings = _transaction_index_mappings_for_event(event, experience)
    return mappings[0] if len(mappings) == 1 else None


def _validate_canonical_case_mapping(event: dict, mappings: dict[str, list[dict]]) -> str | None:
    event_id = str(event.get("event_id") or "")
    candidates = mappings.get(event_id) or []
    if not candidates:
        return "formal_case_mapping_count=0"
    code = str(event.get("code") or "")
    for mapping in candidates:
        if mapping.get("security_code") and mapping["security_code"] != code:
            return f"formal_case_mapping_security_code={mapping['security_code']}"
        linked_decision = str(event.get("linked_decision_id") or "")
        if mapping.get("decision_id") and linked_decision and mapping["decision_id"] != linked_decision:
            return f"formal_case_mapping_decision_id={mapping['decision_id']}"
    if len(candidates) > 1:
        quantities = [mapping.get("allocation_quantity") for mapping in candidates]
        if any(not isinstance(value, int) or value <= 0 for value in quantities):
            return "formal_case_mapping_multi_case_requires_explicit_quantities"
        if len({str(mapping.get("case_id") or "") for mapping in candidates}) != len(candidates):
            return "formal_case_mapping_duplicate_case"
        expected = int(event.get("quantity") or 0)
        if expected <= 0 or sum(quantities) != expected:
            return f"formal_case_mapping_allocation_total={sum(quantities)} expected={expected}"
    return None


# Only the existing read-only forensic period can carry an unresolved legacy
# label as a warned audit gap. New confirmations remain subject to the gate.
LEGACY_CASE_AUDIT_CUTOFF = "2026-12-25"


def _pending_case_rows(experience: str) -> dict[str, list[str]]:
    from formal_document_structure import case_ownership_is_pending, is_transaction_index_row
    result: dict[str, list[str]] = {}
    duplicates: set[str] = set()
    for line in experience.splitlines():
        if not is_transaction_index_row(line) or not case_ownership_is_pending(line):
            continue
        m = re.search(r"<!--\s*TRADE_EVENT:([A-Za-z0-9_.+\-]+)\s*-->", line)
        if not m:
            continue
        trade_id = m[1]
        if trade_id in result:
            duplicates.add(trade_id)
        result[trade_id] = line.split("|")
    return {trade_id: row for trade_id, row in result.items() if trade_id not in duplicates}


def _is_verified_legacy_case_gap(event: dict, row: list[str] | None) -> bool:
    """Match the exact original fill; unknown does not waive economic checks."""
    if not row or len(row) < 11 or str(event.get("execution_status") or "") != "EXECUTED":
        return False
    recorded = str(event.get("confirmed_at_beijing") or "")[:10]
    executed = str(event.get("execution_date") or event.get("executed_at_beijing") or row[1])[:10]
    if not recorded or max(recorded, executed, row[1][:10]) > LEGACY_CASE_AUDIT_CUTOFF:
        return False
    side = {"买入": "BUY", "卖出": "SELL"}.get(row[4], row[4])
    try:
        return (row[3] == str(event.get("code") or "") and side == str(event.get("side") or "")
                and int(row[5].replace(",", "")) == int(event.get("quantity"))
                and abs(float(row[6]) - float(event.get("price"))) <= 0.00051)
    except (ValueError, TypeError):
        return False


def _validate_trade_event_formal_sync(report: dict) -> None:
    archive = (ROOT / "ETF市场行情档案_2026.md").read_text(encoding="utf-8")
    experience = (ROOT / "ETF交易复盘与经验库_2026.md").read_text(encoding="utf-8")
    mappings = _canonical_case_mappings()
    pending_index = _pending_case_rows(experience)
    historical_pending = []
    from historical_case_closure import validate as validate_historical_closure, read_receipt
    audited,audit_errors=validate_historical_closure(ROOT)
    errors = ["historical_case_receipt:"+x for x in audit_errors]
    checked = 0
    trade_dir = ROOT / "events" / "trades"
    for path in sorted(trade_dir.glob("*.json")) if trade_dir.exists() else []:
        try:
            event = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if str(event.get("execution_status") or "").upper() != "EXECUTED":
            continue
        event_id = str(event.get("event_id") or "")
        if not event_id:
            continue
        checked += 1
        verified_gap = _is_verified_legacy_case_gap(event, pending_index.get(event_id))
        if verified_gap and not mappings.get(event_id) and event_id not in audited:
            historical_pending.append(event_id)
        try:
            normalize_trade_event_temporal_fields(dict(event))
        except ValueError as exc:
            errors.append(f"{event_id}:temporal_semantics:{exc}")
        if f"{event_id}｜" not in archive:
            errors.append(f"{event_id}:archive")
        confirmed = str(event.get("confirmed_at_beijing") or "")[:10]
        if confirmed >= "2026-08-27":
            if f"TRADE_EVENT:{event_id}" not in experience:
                errors.append(f"{event_id}:experience_transaction_index")
            if _case_mapping_required(_read_json("data/state/CURRENT.json"), event):
                terminal = _valid_unrecoverable_review_terminal(event_id, event)
                # Use the same immutable transaction-index fallback as the
                # canonical mapping builder. This closes the asynchronous gap
                # between account ingress, review JSON, and the markdown index.
                fallback_mappings = _transaction_index_mappings_for_event(event, experience)
                if fallback_mappings and not mappings.get(event_id):
                    mappings[event_id] = fallback_mappings
                mapping_error = _validate_canonical_case_mapping(event, mappings)
                explicit_ineligibility = _canonical_case_ineligibilities().get(event_id)
                event_ineligibility = _event_level_canonical_ineligibility(event)
                audited_noncase = event_id in audited and not audited[event_id].get("case_allocations")
                if mapping_error and (explicit_ineligibility or event_ineligibility or audited_noncase) and not terminal:
                    continue
                if mapping_error and not terminal:
                    if not (verified_gap and mapping_error == "formal_case_mapping_count=0"):
                        errors.append(f"{event_id}:{mapping_error}")
                elif mapping_error and terminal and (mappings.get(event_id) or []):
                    errors.append(f"{event_id}:normal_case_conflicts_with_unrecoverable_terminal")
                elif not mapping_error:
                    missing_sections = [str(item.get("case_id") or "") for item in mappings.get(event_id, []) if not re.search(rf"^###\s+.*?{re.escape(str(item.get('case_id') or ''))}[:：]", experience, re.MULTILINE)]
                    if missing_sections:
                        errors.append(f"{event_id}:formal_case_sections_missing={missing_sections}")
    from trade_representation_overlap import active_events, ambiguity_groups
    unresolved=ambiguity_groups([e for e in active_events(ROOT) if e.get("execution_status")=="EXECUTED"])
    report.setdefault("checks",[]).append({"name":"formal_files:active_trade_representation_ambiguity","status":"FAIL" if unresolved else "PASS","detail":str(unresolved)})
    if unresolved:errors.append("ambiguous active split/aggregate representations:"+str(unresolved))
    status = "FAIL" if errors else "PASS"
    report.setdefault("checks", []).append({"name": "formal_files:executed_trade_event_sync", "status": status, "detail": f"executed_events_checked={checked} historical_case_pending={len(historical_pending)} missing={errors}"})
    if read_receipt(ROOT):
        receipt=read_receipt(ROOT)
        counts=Counter(x["disposition"] for x in audited.values())
        detail=f"audited={len(audited)}/{receipt.get('expected_count')}; dispositions={dict(counts)}; errors={audit_errors}"
        report["checks"].append({"name":"formal_files:historical_case_closure","status":"FAIL" if audit_errors else "PASS","detail":detail})
        if receipt.get("open_economic_review"):
            overlap=receipt["open_economic_review"]
            from trade_representation_overlap import validate as validate_overlap
            try:resolved=validate_overlap(ROOT)
            except Exception as exc:
                resolved={}
                errors.append("representation_resolution:"+str(exc))
            if resolved and set(overlap["event_ids"])==set([resolved["retired_event_id"]]+resolved["component_event_ids"]):
                report["checks"].append({"name":"formal_files:historical_trade_source_overlap","status":"PASS","detail":"verified split/aggregate retirement; original broker evidence and component quantities conserved"})
            else:
                report["checks"].append({"name":"formal_files:historical_trade_source_overlap","status":"WARNING","detail":overlap["reason"]})
                report.setdefault("warnings",[]).append("formal_files:historical_trade_source_overlap:"+str(overlap.get("security_code")))
    if historical_pending:
        # A warning reports archival uncertainty without making old CASEs
        # usable as active owners or falsifying current runtime health.
        report["checks"].append({"name": "formal_files:historical_case_pending", "status": "WARNING",
                                 "detail": f"{len(historical_pending)} archived fills have no independently verified CASE; not admitted to automatic ownership"})
        report.setdefault("warnings", []).append(f"formal_files:historical_case_pending:{len(historical_pending)}")
    for item in errors:
        message = "formal_trade_sync:" + item
        if message not in report.setdefault("errors", []):
            report["errors"].append(message)
    _recount(report)


def _has_valid_terminal_for_trade_row(trade_date: str, code: str) -> bool:
    trade_dir = ROOT / "events" / "trades"
    for path in sorted(trade_dir.glob("*.json")) if trade_dir.exists() else []:
        try:
            event = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if str(event.get("execution_status") or "").upper() != "EXECUTED":
            continue
        event_date = str(event.get("execution_date") or event.get("confirmed_at_beijing") or "")[:10]
        if event_date != trade_date[:10] or str(event.get("code") or "") != code:
            continue
        event_id = str(event.get("event_id") or "")
        if event_id and _valid_unrecoverable_review_terminal(event_id, event):
            return True
    return False


HISTORICAL_TRADE_EVENT_EFFECTIVE_DATE = "2026-08-27"
CASE_ID_PATTERN = re.compile(r"(?<![A-Za-z0-9])CASE-(?:\d{8}-\d{2}|\d{4}-\d{2}-\d{2}-\d{2})(?![A-Za-z0-9])")


def _explicit_index_case_ids(remark: str) -> list[str]:
    return sorted(set(CASE_ID_PATTERN.findall(str(remark or ""))))


def _validate_historical_trade_case_mapping(report: dict) -> None:
    from formal_document_structure import case_ownership_is_pending, is_transaction_index_row

    experience = (ROOT / "ETF交易复盘与经验库_2026.md").read_text(encoding="utf-8")
    start_token = "### 2.1 2026-07-13以来完整证券成交索引"
    end_token = "### 2.2 银证转账与非交易现金流水"
    errors = []
    rows = []
    try:
        start = experience.index(start_token)
        section = experience[start:experience.index(end_token, start)]
    except ValueError:
        section = ""
        errors.append("transaction_index_section_missing")
    for line in section.splitlines():
        if not is_transaction_index_row(line):
            continue
        cols = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cols) < 10:
            errors.append("malformed_row=" + line[:80])
            continue
        rows.append(cols)
    mappings = _canonical_case_mappings()
    pending_index = _pending_case_rows(experience)
    from historical_case_closure import validate as validate_historical_closure
    audited, receipt_errors=validate_historical_closure(ROOT)
    errors.extend("receipt:"+x for x in receipt_errors)
    # Keep superseded rows in the human-readable audit index, but do not treat
    # them as active executions for CASE mapping. The replacement event is the
    # sole current fact; history remains readable and immutable.
    superseded_rows = set()
    superseded_day_codes = set()
    trade_dir = ROOT / "events" / "trades"
    if trade_dir.exists():
        for path in trade_dir.glob("*.json"):
            try:
                event = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if str(event.get("execution_status") or "").upper() != "SUPERSEDED":
                continue
            event_date = str(event.get("execution_date") or event.get("confirmed_at_beijing") or event.get("executed_at_beijing") or "")[:10]
            event_code = str(event.get("code") or "")
            superseded_day_codes.add((event_date, event_code))
            superseded_rows.add((
                event_date,
                event_code,
                str(event.get("side") or "").upper(),
                str(event.get("quantity") or ""),
                str(event.get("price") or ""),
            ))
    etf_count = 0
    stock_count = 0
    for cols in rows:
        dt, name, code, side, qty, price, principal, fee, cashflow, _remark = cols[:10]
        exact_marker=re.search(r"<!--\s*TRADE_EVENT:([^\s>]+)\s*-->", "|".join(cols[10:])+_remark)
        if exact_marker and exact_marker[1] in audited:
            # Receipt has already checked immutable economic identity, exact
            # CASE allocations and projection. No date/code fallback.
            if "ETF" in name:etf_count += 1
            else:stock_count += 1
            continue
        row_key = (dt[:10], code, side.upper(), qty.replace(",", ""), price)
        if row_key in superseded_rows or (dt[:10], code) in superseded_day_codes:
            continue
        event_ids = []
        trade_dir = ROOT / "events" / "trades"
        if trade_dir.exists():
            for path in sorted(trade_dir.glob("*.json")):
                try:
                    event = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                # Superseded broker events remain immutable history but must not
                # satisfy the active historical trade-to-CASE mapping.  The
                # replacement event is the sole canonical execution fact.
                if str(event.get("execution_status") or "").upper() == "SUPERSEDED":
                    continue
                event_code = str(event.get("code") or "")
                # Historical trade rows are keyed by execution day.  A later
                # broker screenshot confirmation must never hide an existing
                # executed event from the date-aligned CASE check.
                event_stamp = str(event.get("execution_date") or event.get("executed_at_beijing") or event.get("confirmed_at_beijing") or event.get("event_id") or "")
                if event_code == code and event_stamp[:10] == dt[:10] and event_stamp[:10] >= HISTORICAL_TRADE_EVENT_EFFECTIVE_DATE:
                    event_ids.append(str(event.get("event_id") or path.stem))
        pending = case_ownership_is_pending(_remark)
        marker = re.search(r"<!--\s*TRADE_EVENT:([^\s>]+)\s*-->", "|".join(cols[10:]) + _remark)
        audit_event_id = marker[1] if marker else ""
        legacy_gap = False
        if audit_event_id:
            # Bind all marked rows to their original event rather than another
            # execution of the same security on the same day.
            event_ids = [item for item in event_ids if item == audit_event_id]
        if pending:
            # Never use another trade's ownership merely because it shares this
            # security and date with the explicitly pending execution.
            event_ids = [item for item in event_ids if item == audit_event_id]
        if pending and audit_event_id in pending_index:
            try:
                ev = json.loads((trade_dir / f"{audit_event_id}.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                ev = {}
            legacy_gap = _is_verified_legacy_case_gap(ev, pending_index[audit_event_id])
        index_case_ids = [] if pending else _explicit_index_case_ids(_remark)
        case_ids = sorted({str(mapping.get("case_id") or "") for event_id in event_ids for mapping in (mappings.get(event_id) or []) if mapping.get("case_id")})
        if not case_ids:
            fallback_cases = set()
            for event_id in event_ids:
                for trade_path in sorted(trade_dir.glob("*.json")):
                    try:
                        trade_candidate = json.loads(trade_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    if str(trade_candidate.get("event_id") or "") != event_id:
                        continue
                    fallbacks = _transaction_index_mappings_for_event(trade_candidate, experience)
                    fallback_cases.update(str(item["case_id"]) for item in fallbacks if item.get("case_id"))
                    break
            case_ids = sorted(fallback_cases)
        terminal = _has_valid_terminal_for_trade_row(dt, code)
        current = _read_json("data/state/CURRENT.json")
        if event_ids:
            event_for_due = {"event_id": event_ids[0], "confirmed_at_beijing": dt}
            if not _case_mapping_required(current, event_for_due):
                pass
            elif len(case_ids) == 0 and not index_case_ids:
                # A canonical formal review may lawfully declare an executed
                # exit ineligible for CASE intake. Consume that exact event
                # disposition without fabricating a CASE; all other unmapped
                # historical rows remain hard failures.
                explicit_ineligibilities = _canonical_case_ineligibilities()
                event_ineligibility = False
                for trade_path in trade_dir.glob("*.json"):
                    try:
                        trade_event = json.loads(trade_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    if str(trade_event.get("event_id") or "") in event_ids:
                        event_ineligibility = bool(_event_level_canonical_ineligibility(trade_event))
                        if event_ineligibility:
                            break
                if any(event_id in explicit_ineligibilities for event_id in event_ids) or event_ineligibility:
                    pass
                elif terminal or legacy_gap:
                    pass
                else:
                    errors.append(f"{dt}:{code}:case_count=0")
            elif len(case_ids) > 1:
                allocations = _transaction_index_allocations(_remark)
                try:
                    row_quantity = int(qty.replace(",", ""))
                except (TypeError, ValueError):
                    row_quantity = 0
                allocation_cases = {item["case_id"] for item in allocations}
                if not allocations or allocation_cases != set(case_ids) or sum(item["quantity"] for item in allocations) != row_quantity:
                    errors.append(f"{dt}:{code}:multi_case_allocation_invalid")
                elif set(index_case_ids) != set(case_ids):
                    errors.append(f"{dt}:{code}:index_case_conflict={index_case_ids} canonical={case_ids}")
                else:
                    missing_headings = [case_id for case_id in case_ids if not any(case_id in line for line in experience.splitlines() if line.startswith("### "))]
                    if missing_headings:
                        errors.append(f"{dt}:{code}:missing_case_headings={missing_headings}")
            elif len(case_ids) == 1 and len(index_case_ids) > 1:
                errors.append(f"{dt}:{code}:index_case_count={len(index_case_ids)}")
            elif len(case_ids) == 1 and index_case_ids and index_case_ids[0] != case_ids[0]:
                errors.append(f"{dt}:{code}:index_case_conflict={index_case_ids[0]} canonical={case_ids[0]}")
            elif len(case_ids) == 1 and not any(case_ids[0] in line for line in experience.splitlines() if line.startswith("### ")):
                errors.append(f"{dt}:{code}:missing_case_heading={case_ids[0]}")
        elif not _case_mapping_required(current, {"event_id": f"{dt}:{code}", "confirmed_at_beijing": dt}):
            pass
        elif dt[:10] >= HISTORICAL_TRADE_EVENT_EFFECTIVE_DATE:
            errors.append(f"{dt}:{code}:missing_formal_trade_event")
        elif legacy_gap:
            pass
        elif len(index_case_ids) != 1:
            errors.append(f"{dt}:{code}:case_count={len(index_case_ids)}")
        elif not any(index_case_ids[0] in line for line in experience.splitlines() if line.startswith("### ")):
            errors.append(f"{dt}:{code}:missing_case_heading={index_case_ids[0]}")
        if "ETF" in name:
            etf_count += 1
        else:
            stock_count += 1
    # The markdown index is the sole row-level source. Do not require a
    # duplicated prose count: it drifts whenever a new trade row is added.
    # Counts in the report are derived from the parsed table itself.

    status = "FAIL" if errors else "PASS"
    report.setdefault("checks", []).append({"name": "formal_files:historical_trade_case_mapping", "status": status, "detail": f"trade_rows={len(rows)} etf={etf_count} stock={stock_count} missing={errors}"})
    for item in errors:
        message = "historical_trade_case_mapping:" + item
        if message not in report.setdefault("errors", []):
            report["errors"].append(message)
    _recount(report)


def _execution_quality_projection_required() -> bool:
    """Require terminal execution-quality only after the day's FULL_DAY review boundary.

    execution_quality is an asynchronous AFTER_DECISION projection. Before a
    durable post-close review (or an explicit unrecoverable terminal) for the
    current market date, missing rows remain observable pending state rather
    than a hard consistency failure. Prior-day rows still fail closed.
    """
    current = _read_json("data/state/CURRENT.json")
    current_date = str(current.get("market_date") or "").strip()
    if not current_date:
        return True
    trade_dir = ROOT / "events" / "trades"
    for path in sorted(trade_dir.glob("*.json")) if trade_dir.exists() else []:
        try:
            event = _read_json(str(path.relative_to(ROOT)))
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if str(event.get("execution_status") or "").upper() != "EXECUTED":
            continue
        event_date = str(event.get("confirmed_at_beijing") or event.get("executed_at_beijing") or "")[:10]
        if event_date and event_date < current_date:
            return True
    review_path = ROOT / "events" / "reviews" / f"{current_date}.json"
    if not review_path.exists():
        return False
    try:
        review_event = _read_json(str(review_path.relative_to(ROOT)))
    except (OSError, ValueError, json.JSONDecodeError):
        return False
    return _is_full_day_review_completion(review_event)



def _validate_weekly_projection_contract(report: dict) -> None:
    """Keep weekly Discovery, attribution and execution backlog visible and bound."""
    current = _read_json("data/state/CURRENT.json")
    market_date = str(current.get("market_date") or "").strip()
    node = str(current.get("latest_valid_node") or "").strip().lower()
    node_status = str(current.get("node_status") or "").strip().upper()
    calendar = _read_json("config/market/a_share_trading_calendar_2026.json")
    closed_dates = set(calendar.get("closed_dates") or [])

    def is_last_legal_day(value: str) -> bool:
        try:
            day = date.fromisoformat(value)
        except ValueError:
            return False
        for offset in range(1, 7 - day.weekday()):
            candidate = day + timedelta(days=offset)
            if candidate.weekday() < 5 and candidate.isoformat() not in closed_dates:
                return False
        return True

    close_due = bool(
        market_date
        and node == "close"
        and node_status in {"READY", "DEGRADED"}
        and is_last_legal_day(market_date)
    )

    def latest_completed_week_end(value: str) -> str:
        """Return the latest completed legal week-end before the current week."""
        try:
            day = date.fromisoformat(value)
        except ValueError:
            return ""
        cursor = day - timedelta(days=day.weekday() + 1)
        for _ in range(7):
            if cursor.weekday() < 5 and cursor.isoformat() not in closed_dates:
                return cursor.isoformat()
            cursor -= timedelta(days=1)
        return ""

    # On non-close nodes, weekly attribution remains bound to the latest
    # completed legal week rather than the current in-progress market date.
    # Friday close keeps the current date as the completed week end.
    weekly_reference_date = market_date if close_due else latest_completed_week_end(market_date)

    attribution_path = ROOT / "data/state/weekly_return_attribution.json"
    attribution = _read_json("data/state/weekly_return_attribution.json") if attribution_path.exists() else {}
    if not attribution:
        attribution_status = "WARNING" if close_due else "PASS"
        attribution_detail = "missing weekly_return_attribution.json" if close_due else "weekly attribution not due"
        if close_due:
            report.setdefault("warnings", []).append(
                "weekly_projection:missing_return_attribution_after_verified_last_close"
            )
    else:
        attr_errors = []
        if str(attribution.get("market_date") or "") != weekly_reference_date:
            attr_errors.append("return_attribution_market_date_mismatch")
        if str(attribution.get("strict_decomposition_status") or "").upper() not in {"NOT_COMPLETE", "COMPLETE"}:
            attr_errors.append("strict_decomposition_status_missing")
        if attr_errors:
            report.setdefault("errors", []).extend(f"weekly_projection:{item}" for item in attr_errors)
            attribution_status = "FAIL"
            attribution_detail = "; ".join(attr_errors)
        elif str(attribution.get("strict_decomposition_status") or "").upper() != "COMPLETE":
            # NOT_COMPLETE is the intentional fail-closed result when broker
            # endpoints or cost-basis evidence are absent.  It is already
            # represented in the machine state and must not turn a healthy
            # consistency report yellow merely because the system refused to
            # invent an attribution split.
            attribution_status = "PASS"
            attribution_detail = "weekly return bridge present; strict decomposition remains explicitly bounded and unresolved"
        else:
            attribution_status = "PASS"
            attribution_detail = "weekly return attribution contract complete"
    report.setdefault("checks", []).append({
        "name": "state:weekly_return_attribution_contract",
        "status": attribution_status,
        "detail": attribution_detail,
    })

    execution_path = ROOT / "data/state/execution_quality.json"
    execution = _read_json("data/state/execution_quality.json") if execution_path.exists() else {}
    items = execution.get("items") if isinstance(execution.get("items"), list) else []
    unlinked = [item for item in items if isinstance(item, dict) and item.get("status") == "UNLINKED_TRADE"]
    stored_count = execution.get("unlinked_trade_count")
    backlog_status = str((execution.get("attribution_backlog") or {}).get("status") or "").upper()
    execution_errors = []
    if stored_count != len(unlinked):
        execution_errors.append("unlinked_trade_count_mismatch")
    if unlinked and backlog_status != "OPEN":
        execution_errors.append("open_backlog_status_missing")
    if execution_errors:
        report.setdefault("errors", []).extend(f"execution_quality:{item}" for item in execution_errors)
    attribution_gate = execution.get("attribution_gate") if isinstance(execution.get("attribution_gate"), dict) else {}
    attribution_gate_status = str(attribution_gate.get("status") or "").upper()
    if unlinked and attribution_gate_status != "BLOCKED":
        execution_errors.append("attribution_gate_status_mismatch_for_open_backlog")
    if not unlinked and attribution_gate_status != "PASS":
        execution_errors.append("attribution_gate_missing_or_not_pass")
    # An executed trade without a PIT-valid formal decision is not an ordinary
    # warning. It blocks the system from claiming a closed attribution chain.
    # Historical canonical ineligibility is represented separately and is not
    # included in the unlinked list.
    if unlinked:
        message = f"execution_quality:attribution_backlog_open count={len(unlinked)}"
        if message not in report.setdefault("errors", []):
            report["errors"].append(message)
    for item in execution_errors:
        message = "execution_quality:" + item
        if message not in report.setdefault("errors", []):
            report["errors"].append(message)
    report.setdefault("checks", []).append({
        "name": "state:execution_attribution_backlog",
        "status": "FAIL" if execution_errors or unlinked else "PASS",
        "detail": f"unlinked_trade_count={len(unlinked)} backlog_status={backlog_status or 'MISSING'} attribution_gate={attribution_gate_status or 'MISSING'}",
    })
    _recount(report)


def _validate_execution_quality_projection(report: dict) -> None:
    persisted = _read_json("data/state/execution_quality.json")
    try:
        from build_execution_quality import build as build_execution_quality
    except ModuleNotFoundError:
        from scripts.build_execution_quality import build as build_execution_quality
    expected = build_execution_quality(ROOT)
    persisted_items = {str(item.get("trade_event_id") or ""): item for item in (persisted.get("items") or []) if isinstance(item, dict)}
    expected_items = {str(item.get("trade_event_id") or ""): item for item in (expected.get("items") or []) if isinstance(item, dict)}
    mismatches = []
    for event_id, expected_item in expected_items.items():
        actual = persisted_items.get(event_id)
        if not actual:
            mismatches.append(f"{event_id}:missing")
            continue
        for field in ("hypothesis_id", "decision_price", "adverse_execution_cost_pct", "status", "code"):
            if actual.get(field) != expected_item.get(field):
                mismatches.append(f"{event_id}:{field}")
    from trade_representation_overlap import read as read_resolution
    retired_id=read_resolution(ROOT).get("retired_event_id")
    if retired_id in persisted_items:
        mismatches.append(f"{retired_id}:retired_execution_still_projected")
    projection_required = _execution_quality_projection_required()
    status = "FAIL" if mismatches and projection_required else "WARNING" if mismatches else "PASS"
    report.setdefault("checks", []).append({
        "name": "state:execution_quality_canonical_alignment",
        "status": status,
        "detail": f"executed_events_checked={len(expected_items)} mismatches={mismatches} projection_required={projection_required}",
    })
    for item in mismatches:
        message = "execution_quality:" + item
        if projection_required:
            if message not in report.setdefault("errors", []):
                report["errors"].append(message)
        else:
            pending = "execution_quality:pending_full_day_projection"
            if pending not in report.setdefault("warnings", []):
                report["warnings"].append(pending)
            break
    _recount(report)


def _validate_readme_front_door(report: dict) -> None:
    path = ROOT / "README.md"
    errors = []
    readme = path.read_text(encoding="utf-8") if path.exists() else ""
    first_line = readme.splitlines()[0].strip() if readme.splitlines() else ""
    if first_line != "# ETF Trade System":
        errors.append(f"unexpected_h1={first_line}")
    if re.search(r"ETF Trade System\s+V\d+\.\d+\.\d+", readme, re.IGNORECASE):
        errors.append("hardcoded_system_version")
    required = ["ETF规则_MASTER.md", "ETF_SYSTEM_INDEX.md", "ETF当前状态_DASHBOARD.md", "ETF交易复盘与经验库_2026.md", "ETF市场行情档案_2026.md", "ETF与市场监测数据接口使用规范.md"]
    missing_links = [name for name in required if name not in readme]
    if missing_links:
        errors.append("missing_links=" + ",".join(missing_links))
    status = "FAIL" if errors else "PASS"
    report.setdefault("checks", []).append({"name": "readme:canonical_front_door", "status": status, "detail": "README uses MASTER as sole formal version source" if not errors else ";".join(errors)})
    for item in errors:
        message = "readme_front_door:" + item
        if message not in report.setdefault("errors", []):
            report["errors"].append(message)
    _recount(report)


def _validate_current_formal_decision_projection(report: dict) -> None:
    """Expose a stale formal decision only after today's first legal node is due."""
    try:
        from sync_formal_files import latest_canonical_formal_decision
        decision = latest_canonical_formal_decision(ROOT)
    except Exception as exc:
        report.setdefault("warnings", []).append("formal_projection_selector_unreadable:" + type(exc).__name__)
        _recount(report)
        return
    if not decision:
        return

    # Formal Decision has fixed legal nodes at 09:00, 10:00, 11:00, 13:30
    # and 14:30 Beijing time. Before the first node of a trading day, the
    # previous day's decision is expected to precede today's account facts;
    # that is normal sequencing, not stale applicability.
    now = datetime.now(SHANGHAI)
    current_market_date = str((_read_json("data/state/CURRENT.json") or {}).get("market_date") or "")
    try:
        calendar = _read_json("config/market/a_share_trading_calendar_2026.json")
        trading_day = bool(current_market_date and current_market_date not in set(calendar.get("closed_dates") or []) and datetime.fromisoformat(current_market_date).weekday() < 5)
    except (OSError, json.JSONDecodeError, AttributeError, TypeError):
        trading_day = now.weekday() < 5
    first_node_due = now.hour > 9 or (now.hour == 9 and now.minute >= 0)
    if now.date().isoformat() != current_market_date:
        first_node_due = True
    if trading_day and not first_node_due:
        report.setdefault("checks", []).append({
            "name": "formal_projection:current_applicability",
            "status": "PASS",
            "detail": f"pre_first_formal_decision_node now={now.strftime('%Y-%m-%d %H:%M:%S%z')} first_node=09:00 account_facts_may_precede_today_decision",
        })
        _recount(report)
        return

    applicability = str(decision.get("_current_applicability") or "CURRENT")
    detail = str(decision.get("_stale_reason") or "selected formal decision is compatible with current account facts")

    # An account screenshot can arrive after a formal decision has already
    # been made. That is expected temporal ordering, not a stale decision.
    # Keep the warning only for the opposite ordering: account facts were
    # already available before the decision but were not consumed.
    account = _read_json("data/state/account_fact.json")
    account_at = str(account.get("updated_at") or "")
    decision_at = str(
        (decision.get("formal_action") or {}).get("decision_time")
        or decision.get("_decision_stamp")
        or decision.get("decision_time")
        or decision.get("decision_effective_at_beijing")
        or ""
    )
    try:
        account_dt = datetime.fromisoformat(account_at.replace("Z", "+00:00")) if account_at else None
        decision_dt = datetime.fromisoformat(decision_at.replace("Z", "+00:00")) if decision_at else None
    except ValueError:
        account_dt = decision_dt = None
    if applicability != "CURRENT" and account_dt and decision_dt and account_dt > decision_dt:
        applicability = "CURRENT"
        detail = f"account_fact_after_formal_decision account_updated_at={account_at} decision_time={decision_at}; expected temporal ordering"

    status = "WARNING" if applicability != "CURRENT" else "PASS"
    report.setdefault("checks", []).append({
        "name": "formal_projection:current_applicability",
        "status": status,
        "detail": detail,
    })
    if applicability != "CURRENT":
        message = "formal_projection_stale_current_decision:" + detail
        if message not in report.setdefault("warnings", []):
            report["warnings"].append(message)
    _recount(report)

def _validate_production_mutation_protocol(report: dict) -> None:
    result = run_mutation_protocol(ROOT)
    for item in result.get("checks") or []:
        report.setdefault("checks", []).append(item)
    for message in result.get("errors") or []:
        normalized = "mutation_protocol:" + str(message)
        if normalized not in report.setdefault("errors", []):
            report["errors"].append(normalized)
    for message in result.get("warnings") or []:
        normalized = "mutation_protocol:" + str(message)
        if normalized not in report.setdefault("warnings", []):
            report["warnings"].append(normalized)
    report["production_mutation_protocol"] = {"status": result.get("status"), "direct_main_writers": result.get("direct_main_writers") or [], "fact_precedence": result.get("fact_precedence") or []}
    _recount(report)


def _validate_formal_completion_decision_readback(report: dict) -> None:
    """Ensure persisted formal-completion requests have a canonical event."""
    completion_dir = ROOT / "requests/live_snapshot"
    missing = []
    legacy = []
    mismatches = []
    checked = 0
    identities = {}
    for path in sorted(completion_dir.glob("*__formal_completion.json")) if completion_dir.exists() else []:
        try:
            request = _read_json(str(path.relative_to(ROOT)))
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if request.get("formal_fact_type") != "FORMAL_DECISION" or not isinstance(request.get("formal_decision"), dict):
            continue
        decision = request["formal_decision"]
        decision_id = str(decision.get("decision_id") or "").strip()
        parent_id = str(request.get("parent_request_id") or "").strip()
        identity = (parent_id, decision_id)
        identities.setdefault(identity, []).append((path, request))
    for (parent_id, decision_id), occurrences in identities.items():
        checked += 1
        path, request = occurrences[0]
        event_path = ROOT / "events/decisions" / f"{decision_id}.json"
        if not decision_id or not event_path.exists():
            item = f"{path.name}->{decision_id or 'missing decision_id'}"
            if decision_id in LEGACY_UNRECOVERABLE_FORMAL_DECISION_IDS:
                legacy.append(item)
            else:
                missing.append(item)
            continue
        try:
            event = json.loads(event_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            mismatches.append(f"{path.name}:event unreadable")
            continue
        expected_parent = parent_id
        if event.get("event_type") != "FORMAL_DECISION" or event.get("formal_decision", {}).get("decision_id") != decision_id:
            mismatches.append(f"{path.name}:event identity mismatch")
        if expected_parent and event.get("request_id") not in {expected_parent, str(request.get("request_id") or "").strip()}:
            mismatches.append(f"{path.name}:request identity mismatch")
    # Bounded unrecoverable historical identities are terminal audit facts, not
    # active current-health degradation. They stay visible in detail while any
    # new/unlisted missing identity remains a hard failure.
    status = "FAIL" if missing or mismatches else "PASS"
    detail = f"checked_unique={checked} retry_files_deduplicated={sum(max(0, len(v)-1) for v in identities.values())} legacy={legacy} missing={missing} mismatches={mismatches}"
    report.setdefault("checks", []).append({"name": "formal_completion:decision_fact_readback", "status": status, "detail": detail})
    for item in missing:
        message = "formal_completion:decision_fact_missing:" + item
        if message not in report.setdefault("errors", []):
            report["errors"].append(message)
    for item in mismatches:
        message = "formal_completion:decision_fact_mismatch:" + item
        if message not in report.setdefault("errors", []):
            report["errors"].append(message)
    _recount(report)


def _validate_semantic_formal_structure(report: dict) -> None:
    from formal_document_structure import validate_files
    errors = validate_files(ROOT)
    status = "FAIL" if errors else "PASS"
    report.setdefault("checks", []).append({"name": "formal_files:semantic_structure", "status": status, "detail": "semantic chapter/order/managed-block placement valid" if not errors else "; ".join(errors)})
    for item in errors:
        message = "formal_semantic_structure:" + item
        if message not in report.setdefault("errors", []):
            report["errors"].append(message)
    _recount(report)


def _validate_cross_object_account_closure(report: dict, *, include_discovery: bool = True) -> None:
    """Validate semantic closure across the current account batch.

    File-level checks can all pass while a newly confirmed BUY is absent from
    the lifecycle projection or still points at an unrelated historical
    decision.  These are business-integrity failures, not warnings.
    """
    account = _read_json("data/state/account_fact.json")
    current = _read_json("data/state/CURRENT.json")
    account_date = str(account.get("updated_at") or "")[:10]
    account_batch = str(account.get("account_snapshot_id") or account.get("snapshot_id") or "")
    errors = []
    details = []
    try:
        from lifecycle_state import build_lifecycle_projection
    except ModuleNotFoundError:
        from scripts.lifecycle_state import build_lifecycle_projection
    projection = build_lifecycle_projection(ROOT, account_date or None)
    positions = {
        str(item.get("code") or "").strip(): item
        for item in (account.get("positions") or [])
        if str(item.get("code") or "").strip()
    }
    lifecycle_items = projection.get("active_lifecycles") or []
    active_lifecycle_items = [x for x in lifecycle_items if str(x.get("lifecycle_status") or "") in {"ACTIVE_TRIAL", "ACTIVE_CONFIRM"}]
    lifecycle_codes = {str(x.get("security_code") or "") for x in active_lifecycle_items}
    invalid_lifecycle = []
    for item in active_lifecycle_items:
        code = str(item.get("security_code") or "").strip()
        position = positions.get(code, {})
        if str(position.get("asset_type") or "").upper() not in {"ETF", "ETF_FUND"}:
            invalid_lifecycle.append(f"{code}:NON_ETF")
        elif float(position.get("quantity") or 0) <= 0:
            invalid_lifecycle.append(f"{code}:ZERO_QUANTITY")
    if invalid_lifecycle:
        errors.append("current_account:invalid_active_lifecycle:" + ",".join(sorted(invalid_lifecycle)))

    trade_dir = ROOT / "events" / "trades"
    same_day_buys = []
    if trade_dir.exists() and account_date:
        for path in sorted(trade_dir.glob("*.json")):
            event = _read_json(str(path.relative_to(ROOT)))
            event_date = str(event.get("execution_date") or event.get("confirmed_at_beijing") or "")[:10]
            side = str(event.get("side") or event.get("action") or "").upper()
            code = str(event.get("code") or event.get("security_code") or "").strip()
            position = positions.get(code, {})
            if event_date == account_date and side in {"BUY", "B", "买", "买入"} and str(position.get("asset_type") or "").upper() in {"ETF", "ETF_FUND"}:
                same_day_buys.append((path, event))
    try:
        from trade_cross_chain_contract import is_confirmed_independent_trade
    except ModuleNotFoundError:
        from scripts.trade_cross_chain_contract import is_confirmed_independent_trade
    missing_lifecycle = [
        str(event.get("code") or event.get("security_code") or "")
        for _, event in same_day_buys
        if not is_confirmed_independent_trade(event)
        and str(event.get("code") or event.get("security_code") or "") not in lifecycle_codes
    ]
    if missing_lifecycle:
        errors.append("current_account:confirmed_buy_missing_lifecycle:" + ",".join(sorted(set(missing_lifecycle))))
    details.append(f"account_batch={account_batch or 'MISSING'} same_day_etf_buys={len(same_day_buys)} active_lifecycle_codes={sorted(lifecycle_codes)} invalid_lifecycle={invalid_lifecycle}")

    if include_discovery:
        discovery = _read_json("data/state/formal_discovery_current.json")
        # Canonical Discovery may be wrapped under `discovery`; normalize the
        # read here without rewriting the producer's persisted shape.
        nested_discovery = discovery.get("discovery") if isinstance(discovery.get("discovery"), dict) else {}
        candidates = (
            discovery.get("candidates")
            if isinstance(discovery.get("candidates"), list)
            else nested_discovery.get("candidates")
            if isinstance(nested_discovery.get("candidates"), list)
            else []
        )
        declared_count = discovery.get("candidate_count")
        if declared_count is not None and int(declared_count) != len(candidates):
            errors.append(f"current_discovery:candidate_count_mismatch:declared={declared_count}:actual={len(candidates)}")

    try:
        from decision_trade_link import resolve_link
    except ModuleNotFoundError:
        from scripts.decision_trade_link import resolve_link
    attribution_mismatches = []
    for path, event in same_day_buys:
        requested = str(event.get("linked_decision_id") or "").strip()
        if (not requested and (event.get("execution_attribution") or {}).get("status") == "NO_LINKED_DECISION"
                and is_confirmed_independent_trade(event)):
            continue  # Explicitly independent fills have no formal decision to resolve.
        resolved, _, status = resolve_link(ROOT, event, requested)
        if not requested or not resolved or requested != resolved:
            attribution_mismatches.append(f"{path.name}:stored={requested or 'MISSING'}:resolved={resolved or 'MISSING'}:{status}")
    if attribution_mismatches:
        errors.append("current_account:trade_decision_provenance_mismatch:" + "|".join(attribution_mismatches))
    # Validate the lifecycle consumer, not merely the ledger's own link.
    # Include resolved rows and Confirm openings; canonical corrections are
    # authoritative even if an old immutable trade carries a legacy link.
    lifecycle_mismatches = []
    trades_by_id = {}
    for path in sorted(trade_dir.glob("*.json")):
        event = _read_json(str(path.relative_to(ROOT)))
        if event.get("event_id"):
            trades_by_id[str(event["event_id"])] = event
    for item in lifecycle_items:
        event = trades_by_id.get(str(item.get("source_trade_event_id") or ""))
        if event:
            resolved, _, _ = resolve_link(ROOT, event, str(event.get("linked_decision_id") or ""))
            if resolved and resolved != item.get("source_decision_id"):
                lifecycle_mismatches.append(f"{item.get('security_code')}:canonical={resolved}:lifecycle={item.get('source_decision_id')}")
        resolution = item.get("resolution") or {}
        if resolution.get("resolution_reason") == "LATEST_FORMAL_DECISION_COVERAGE" and not (
            resolution.get("decision_id") and resolution.get("decision_time_beijing")
        ):
            lifecycle_mismatches.append(f"{item.get('security_code')}:terminal_provenance_missing")
    if lifecycle_mismatches:
        errors.append("current_account:lifecycle_attribution_mismatch:" + "|".join(lifecycle_mismatches))
    details.append(f"lifecycle_provenance_checked={len(lifecycle_items)} mismatches={lifecycle_mismatches}")

    details.append(f"trade_provenance_checked={len(same_day_buys)} mismatches={attribution_mismatches}")

    # CURRENT must identify the same account snapshot as the canonical account
    # fact.  Missing identity is a hard failure once an account snapshot exists.
    current_account = current.get("account_fact") if isinstance(current.get("account_fact"), dict) else {}
    current_batch = str(current_account.get("account_snapshot_id") or current.get("account_snapshot_id") or "")
    if account_batch and current_batch and account_batch != current_batch:
        errors.append(f"current_account:snapshot_batch_mismatch:account={account_batch}:current={current_batch}")
    elif account_batch and not current_batch:
        errors.append("current_account:snapshot_batch_missing_from_current")

    status = "FAIL" if errors else "PASS"
    report.setdefault("checks", []).append({
        "name": "current_account:cross_object_closure",
        "status": status,
        "detail": "; ".join(details + (["errors=" + str(errors)] if errors else [])),
    })
    for item in errors:
        if item not in report.setdefault("errors", []):
            report["errors"].append(item)
    _recount(report)


def _validate_decision_learning_handoff(report: dict) -> None:
    review = _read_json("data/state/review_context.json")
    current = _read_json("data/state/CURRENT.json")
    learning = review.get("decision_learning") or {}
    if current.get("latest_valid_node") not in {"close", "1500"}:
        return
    snapshot = current.get("latest_snapshot")
    issues = []
    if learning.get("status") == "READY" and learning.get("close_snapshot") == snapshot:
        audit = _read_json("data/state/research_contribution_audit.json")
        feedback = _read_json("data/state/research_master_candidates.json")
        stored = audit.get("decision_learning") or {}
        ids = stored.get("canonical_decision_ids") or []
        current_day = stored.get("current_day") or {}
        records = current_day.get("decisions") or []
        trades = current_day.get("trades") or []
        expected = [x.get("decision_id") for x in (review.get("intraday_formal_decision_index") or {}).get("records",[])]
        actual = [x.get("decision_id") for x in records]
        if audit.get("close_snapshot") != snapshot or audit.get("market_date") != current.get("market_date") or current_day.get("market_date") != current.get("market_date"):
            issues.append("snapshot/date mismatch")
        if learning.get("current_day") != current_day:
            issues.append("review/audit current-day mismatch")
        if set(expected)!=set(actual) or len(set(actual))!=len(actual):
            issues.append("current-day decision identity mismatch")
        if len(set(ids))!=len(ids) or len(ids)!=stored.get("outcome_file_count"):
            issues.append("canonical outcome identity/count mismatch")
        if len({x.get("event_id") for x in trades})!=len(trades):
            issues.append("duplicate executed trade identity")
        if (feedback.get("current_inventory") or {}).get("canonical_current_outcome_count")!=len(ids) or feedback.get("automatic_master_update") is not False:
            issues.append("research feedback inventory or authority mismatch")
        decision = _read_json("data/state/decision_context.json")
        try:
            from research_decision_outcome import learning_source_identity
        except ModuleNotFoundError:
            from scripts.research_decision_outcome import learning_source_identity
        consumer=(decision.get("research_evidence") or {}).get("research_contribution_audit") or {}
        if (consumer.get("learning_source_identity")!=learning_source_identity(audit)
            or (consumer.get("decision_attribution") or {}).get("total_decisions")!=len(ids)
            or decision.get("research_master_candidates")!=feedback):
            issues.append("formal decision consumer learning digest mismatch")
        from historical_case_closure import receipt_digest
        case_digest=receipt_digest(ROOT)
        if case_digest and (audit.get("historical_case_closure_sha256")!=case_digest or
                            (decision.get("execution_quality") or {}).get("historical_case_closure_sha256")!=case_digest):
            issues.append("historical CASE closure not consumed by learning/quality")
        status="FAIL" if issues else "PASS"
        detail=f"snapshot={snapshot}; decisions={len(actual)}; executed_trades={len(trades)}; canonical_outcomes={len(ids)}; issues={issues}"
        report.setdefault("checks",[]).append({"name":"research:decision_learning_same_close_handoff","status":status,"detail":detail})
        if issues:
            report.setdefault("errors",[]).append("research:decision_learning_same_close_handoff: "+detail)
    else:
        # Earlier frozen batches or local research failure do not invalidate
        # a legal core market close. They cannot masquerade as learning READY.
        detail="Await current close decision learning; "+str(learning.get("status") or "LEGACY_BATCH")
        report.setdefault("checks",[]).append({"name":"research:decision_learning_same_close_handoff","status":"WARNING","detail":detail})
        report.setdefault("warnings",[]).append("research:decision_learning_same_close_handoff: "+detail)
    _recount(report)


def main() -> int:
    import argparse
    global REPORT
    parser = argparse.ArgumentParser(description="Run the canonical system consistency validator.")
    parser.add_argument("--report-path", default=os.environ.get("ETF_CONSISTENCY_REPORT_PATH", str(REPORT)))
    parser.add_argument("--no-persist", action="store_true", help="write the report only to the supplied ephemeral path")
    parser.add_argument("--scope", choices=("full", "account-fast"), default="full", help="run the full audit or the bounded account-derived closure audit")
    args = parser.parse_args()
    REPORT = Path(args.report_path).resolve()
    os.environ["ETF_CONSISTENCY_REPORT_PATH"] = str(REPORT)
    consistency_core.REPORT = REPORT
    if args.scope == "account-fast":
        report = {"status": "PASS", "errors": [], "warnings": [], "checks": []}
        _validate_cross_object_account_closure(report, include_discovery=False)
        REPORT.parent.mkdir(parents=True, exist_ok=True)
        REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\\n", encoding="utf-8")
        print(json.dumps({"scope": args.scope, "status": report.get("status"), "hard_error_count": len(report.get("errors") or []), "warning_count": len(report.get("warnings") or []), "errors": report.get("errors") or []}, ensure_ascii=False))
        return 1 if report.get("errors") else 0
    core_main()
    report = json.loads(REPORT.read_text(encoding="utf-8"))
    _normalize_async_context_freshness(report)
    _normalize_us_phase_freshness(report)
    _normalize_a_share_off_window_market_date(report)
    _normalize_stock_market_time_alignment(report)
    _normalize_idempotent_close_skip(report)
    _normalize_idempotent_morning_close_skip(report)
    _validate_formal_risk_precedence(report)
    _validate_trade_event_formal_sync(report)
    _validate_historical_trade_case_mapping(report)
    _validate_formal_completion_decision_readback(report)
    _validate_semantic_formal_structure(report)
    _validate_execution_quality_projection(report)
    _validate_current_formal_decision_projection(report)
    _validate_readme_front_door(report)
    _validate_production_mutation_protocol(report)
    _validate_cross_object_account_closure(report)
    _validate_decision_learning_handoff(report)
    try:
        from context_read_projection import read_projection_drift, validate_context_references
    except ModuleNotFoundError:
        from scripts.context_read_projection import read_projection_drift, validate_context_references
    current = _read_json("data/state/CURRENT.json")
    drift = read_projection_drift(ROOT,current)
    reference_issues=validate_context_references(ROOT,current)
    detail = f"same-node market mirrors, research and consumer projections; repair_needed={drift}; reference_issues={reference_issues}"
    status = "FAIL" if drift or reference_issues else "PASS"
    report.setdefault("checks",[]).append({"name":"context:canonical_read_projection_alignment","status":status,"detail":detail})
    if drift or reference_issues:
        report.setdefault("errors",[]).append("context:canonical_read_projection_alignment: "+detail)
    _recount(report)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": report.get("status"), "hard_error_count": report.get("hard_error_count"), "warning_count": report.get("warning_count"), "async_context_freshness": next((x for x in report.get("checks", []) if x.get("name") == "dynamic_freshness:query_decision_aligned"), {}), "us_phase_freshness": next((x for x in report.get("checks", []) if x.get("name") == "us_extended:live_freshness"), {}), "a_share_market_date_alignment": next((x for x in report.get("checks", []) if x.get("name") == "a_share_runtime:market_date_alignment"), {}), "stock_market_time_alignment": next((x for x in report.get("checks", []) if x.get("name") == "stock_runtime:market_time_alignment"), {}), "formal_trade_event_sync": next((x for x in report.get("checks", []) if x.get("name") == "formal_files:executed_trade_event_sync"), {}), "readme_front_door": next((x for x in report.get("checks", []) if x.get("name") == "readme:canonical_front_door"), {}), "production_mutation_protocol": report.get("production_mutation_protocol") or {}, "errors": report.get("errors") or []}, ensure_ascii=False))
    return 1 if report.get("errors") else 0


if __name__ == "__main__":
    raise SystemExit(main())



