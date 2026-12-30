from __future__ import annotations

import json
import os
import sys
from pathlib import Path

try:
    from context_read_projection import compact_review, same_current
    from state_manager import atomic_json_write, build_decision_context, now_utc, read_account_fact, read_current
    from rules_version import current_rule_version
    from market_quote_router import build_market_quote_context
    from lifecycle_state import build_lifecycle_projection
    from pulse_history import read_pulse_projection
    from hyperliquid_contribution import build_contribution
    from build_weekly_return_attribution import project as project_weekly_return
except ModuleNotFoundError:
    from scripts.context_read_projection import compact_review, same_current
    from scripts.state_manager import atomic_json_write, build_decision_context, now_utc, read_account_fact, read_current
    from scripts.rules_version import current_rule_version
    from scripts.market_quote_router import build_market_quote_context
    from scripts.lifecycle_state import build_lifecycle_projection
    from scripts.pulse_history import read_pulse_projection
    from scripts.hyperliquid_contribution import build_contribution
    from scripts.build_weekly_return_attribution import project as project_weekly_return

ROOT = Path(os.environ.get("ETF_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()
CLOSE_NODES = {"1500", "close"}
CLOSE_PHASES = {"POST_CLOSE_GRACE", "CLOSED", "OUTSIDE_SESSION"}


def load_projection(root: Path, relative_path: str) -> dict:
    """Load a same-node object projection without inventing fallback facts."""
    path = root / relative_path
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def load_snapshot(root: Path, current: dict) -> dict:
    rel = str(current.get("latest_snapshot") or "")
    if not rel:
        return {}
    path = root / rel
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def build_close_data_contract(root: Path, current: dict) -> dict:
    """Separate A-share session-close effective time from provider observation time.

    A provider may answer a close query after 15:00 and stamp the response with its
    observation/query time. That timestamp must be preserved, but it is not the
    economic effective time of an A-share close price. An explicit close node with
    complete same-day OHLC/volume facts is therefore represented as the 15:00
    session close plus a later provider-observation range.
    """
    snapshot = load_snapshot(root, current)
    market_date = str(current.get("market_date") or snapshot.get("market_date") or "")
    rows = snapshot.get("rows") or []
    complete_rows = bool(rows) and all(
        str(row.get("quality_status") or "").upper() == "PASS"
        and all(row.get(field) is not None for field in ("open", "high", "low", "close", "volume", "amount"))
        for row in rows
    )
    explicit_close_node = (
        str(current.get("latest_valid_node") or "") in CLOSE_NODES
        and str(snapshot.get("node") or "") in CLOSE_NODES
        and str(snapshot.get("planned_time") or "") == "15:00"
    )
    same_market_date = bool(market_date) and str(snapshot.get("market_date") or "") == market_date
    snapshot_pass = str(snapshot.get("quality_status") or "").upper() == "PASS"
    verified = bool(explicit_close_node and same_market_date and snapshot_pass and complete_rows)
    observation_times = sorted(
        str(row.get("as_of_beijing"))
        for row in rows
        if row.get("as_of_beijing")
    )
    return {
        "schema_version": "1.1",
        "status": "VERIFIED_SESSION_CLOSE" if verified else "UNVERIFIED",
        "verified_session_close": verified,
        "market_date": market_date,
        "effective_market_time_beijing": f"{market_date}T15:00:00+08:00" if verified else "",
        "provider_observation_time_min_beijing": observation_times[0] if observation_times else "",
        "provider_observation_time_max_beijing": observation_times[-1] if observation_times else "",
        "snapshot_captured_at_beijing": snapshot.get("captured_at_beijing") or snapshot.get("captured_at") or "",
        "latest_snapshot": current.get("latest_snapshot", ""),
        "snapshot_node": snapshot.get("node", ""),
        "snapshot_planned_time": snapshot.get("planned_time", ""),
        "snapshot_market_phase": snapshot.get("market_phase", ""),
        "row_count": len(rows),
        "complete_rows": complete_rows,
        "rule": "A股显式close节点的15:00完整同日收盘行情，以15:00为价格有效时点；provider在15:00后的时间戳仅表示查询/观察时点，必须保留但不得据此把收盘价误判为15:15后的成交价。若不是显式close节点或字段/质量不完整，则不得套用该语义。",
    }


def load_intraday_formal_decision_index(root: Path, market_date: str) -> dict:
    """Expose the day's latest formal decision evidence without replacing close projections.

    A close Discovery may be a legal empty set.  Post-market review must retain the
    latest intraday formal decision and its Discovery/Hyperliquid time statements
    for attribution and lifecycle review.
    """
    try:
        from research_decision_outcome import canonical_records
    except ModuleNotFoundError:
        from scripts.research_decision_outcome import canonical_records
    canonical,_,conflicts=canonical_records(root)
    records=[]
    for item in canonical:
        if item["market_date"]!=market_date:continue
        payload=item["event"];binding=payload.get("presentation_binding") or {}
        content=item["content"]
        statements=[line.strip() for line in content.replace("\\n","\n").splitlines() if line.strip() and ("Discovery" in line or "Hyperliquid" in line)]
        records.append({
            "decision_id":item["decision_id"],"report_id":binding.get("report_id",payload.get("report_id","")),
            "request_id":binding.get("request_id",payload.get("request_id","")),
            "reviewed_at_beijing":item["decision_time_beijing"] or "",
            "source_event":item["source_path"] if item["source_type"]!="FROZEN_COMPLETION" else "",
            "source_completion_path":item["source_path"] if item["source_type"]=="FROZEN_COMPLETION" else payload.get("source_completion_path",""),
            "source_type":item["source_type"],"content_readback_status":"AVAILABLE" if content else "NOT_AVAILABLE",
            "identity_conflict":item["decision_id"] in conflicts,"discovery_hyperliquid_statements":statements,
        })
    records.sort(key=lambda item: item.get("reviewed_at_beijing", ""))
    return {
        "status": "READY" if records else "MISSING",
        "market_date": str(market_date),
        "count": len(records),
        "latest": records[-1] if records else None,
        "records": records,
        "rule": "完整日复盘同时消费当日最近合法正式决策证据与收盘Discovery；收盘空集合不得覆盖盘中Discovery。",
    }


def refresh_decision_learning(root: Path, current: dict, close_contract: dict) -> dict:
    """Existing close/review producer, no second task or intraday slow path."""
    if not close_contract.get("verified_session_close"):
        return {"status":"NOT_MATURE_CLOSE","market_date":current.get("market_date")}
    try:
        from build_research_contribution_audit import build as build_audit
        from build_research_master_feedback import build as build_feedback
    except ModuleNotFoundError:
        from scripts.build_research_contribution_audit import build as build_audit
        from scripts.build_research_master_feedback import build as build_feedback
    try:
        audit=build_audit(root,str(current.get("market_date") or ""))
        audit["close_snapshot"]=current.get("latest_snapshot")
        feedback=build_feedback(root,audit=audit)
        audit_path=root/"data/state/research_contribution_audit.json"
        feedback_path=root/"data/state/research_master_candidates.json"
        if load_projection(root,"data/state/research_contribution_audit.json")!=audit:
            atomic_json_write(audit_path,audit)
        prior_feedback=load_projection(root,"data/state/research_master_candidates.json")
        if {k:v for k,v in prior_feedback.items() if k!="generated_at"}=={k:v for k,v in feedback.items() if k!="generated_at"}:
            feedback["generated_at"]=prior_feedback.get("generated_at")
        if prior_feedback!=feedback:
            atomic_json_write(feedback_path,feedback)
        return {"status":"READY","market_date":audit["market_date"],"close_snapshot":audit["close_snapshot"],
                "current_day":audit["decision_learning"]["current_day"],
                "source_counts":audit["decision_learning"]["source_counts"],
                "outcome_cohorts":audit["decision_learning"]["outcome_cohorts"],
                "review_candidates":feedback.get("research_review_candidates",[]),
                "decision_attribution":{k:v for k,v in audit["decision_attribution"].items() if k!="evidence_effectiveness"},
                "source_file":"data/state/research_contribution_audit.json",
                "outcomes_dir":"events/research/decision_outcomes",
                "boundary":"后验研究，不产生买入/卖出或规则修改；未知不当作0；仅日期成熟后的价格表现。"}
    except (OSError,ValueError,TypeError,KeyError,AttributeError) as exc:
        # Local evidence failure cannot block a legal market/close publication.
        # Do not advertise a previous day's audit as today's result.
        return {"status":"DEGRADED","market_date":current.get("market_date"),"close_snapshot":current.get("latest_snapshot"),"reason":f"{type(exc).__name__}: {exc}"}


def build(root: Path = ROOT, *, refresh_learning: bool = False) -> dict:
    current = read_current(root)
    account = read_account_fact(root)
    decision = build_decision_context(root)
    node = current.get("latest_valid_node", "")
    data_status = current.get("data_freshness", {})
    market_phase = data_status.get("market_phase", "")
    close_contract = build_close_data_contract(root, current)
    learning = refresh_decision_learning(root,current,close_contract) if refresh_learning else {}
    if not learning:
        audit=load_projection(root,"data/state/research_contribution_audit.json")
        if audit.get("market_date")==current.get("market_date") and audit.get("close_snapshot")==current.get("latest_snapshot"):
            learned=audit.get("decision_learning") or {}
            learning={"status":"READY","market_date":audit["market_date"],"close_snapshot":audit["close_snapshot"],
                      "current_day":learned.get("current_day",{}),"source_file":"data/state/research_contribution_audit.json"}
        else:
            learning={"status":"NOT_CURRENT_CLOSE","market_date":current.get("market_date")}
    discovery_projection = load_projection(root, "data/state/formal_discovery_current.json")
    opportunity_projection = load_projection(root, "data/state/formal_opportunity_current.json")
    intraday_formal_decision_index = load_intraday_formal_decision_index(root, str(current.get("market_date") or ""))
    discovery_pulse_index = read_pulse_projection(root, "DISCOVERY")
    hyperliquid_pulse_index = read_pulse_projection(root, "HYPERLIQUID")
    hyperliquid_contribution = build_contribution(context=hyperliquid_pulse_index, node=str(node), task="TRADE_REVIEW")

    # A verified explicit close node is authoritative even when the provider
    # observation/query timestamp is later than 15:00. For non-close nodes we
    # retain the existing phase-based post-close compatibility path.
    market_close = bool(close_contract.get("verified_session_close")) or (
        node not in CLOSE_NODES and market_phase in {"POST_CLOSE_GRACE", "CLOSED"}
    )
    data_complete = current.get("node_status") == "READY" and data_status.get("status") not in {"DATA_ERROR", "DEGRADED", "STALE", "FAILED"}
    waiting = account["status"] != "VALID"
    if market_close and waiting:
        status = "WAITING_USER"
    elif market_close and data_complete:
        status = "READY_FOR_REVIEW"
    else:
        status = "BLOCKED"

    review_event_path = root / "events" / "reviews" / f"{current.get('market_date', '')}.json"
    formal_review_generated = False
    if review_event_path.exists():
        try:
            prior_event = json.loads(review_event_path.read_text(encoding="utf-8"))
            formal_review_generated = (
                prior_event.get("event_type") == "FORMAL_POST_CLOSE_REVIEW"
                and prior_event.get("market_date") == current.get("market_date")
                and isinstance(prior_event.get("review"), dict)
            )
        except (OSError, json.JSONDecodeError):
            formal_review_generated = False

    event = {
        "event_type": "POST_MARKET_REVIEW_REQUIRED",
        "market_date": current.get("market_date", ""),
        "review_key": current.get("market_date", ""),
        "market_close": market_close,
        "latest_valid_node": node,
        "market_phase": market_phase,
        "close_data_contract": close_contract,
        "market_data_complete": data_complete,
        "need_account_screenshot": waiting,
        "account_fact_status": account["status"],
        "account_updated_at": account.get("updated_at", ""),
        "status": status,
        "same_day_review_idempotent": True,
        "generated_at": now_utc(),
        "rules_version": current_rule_version(root) or decision.get("rules_version", ""),
        "context_file": "data/state/review_context.json",
        "market_quote_router": build_market_quote_context(root),
        "prohibited_outputs": ["trade_amount", "buy_action", "sell_action", "order"],
    }
    review = {
        "generated_at": now_utc(),
        "rules_version": current_rule_version(root) or decision.get("rules_version", ""),
        "market_date": current.get("market_date", ""),
        "review_key": current.get("market_date", ""),
        "market_close": market_close,
        "market_phase": market_phase,
        "close_data_contract": close_contract,
        "weekly_return_attribution": project_weekly_return(root, current, close_contract),
        "daily_market_summary": {
            "latest_valid_node": node,
            "data_status": data_status,
            "provider": data_status.get("provider", ""),
            "latest_snapshot": current.get("latest_snapshot", ""),
            "effective_market_time_beijing": close_contract.get("effective_market_time_beijing", ""),
            "provider_observation_time_max_beijing": close_contract.get("provider_observation_time_max_beijing", ""),
        },
        "current": current,
        "market_quote_router": build_market_quote_context(root),
        "dashboard_summary": decision.get("dashboard_summary", {}),
        "account_fact_status": account["status"],
        "account_updated_at": account.get("updated_at", ""),
        "need_account_screenshot": waiting,
        "review_status": status,
        "waiting_for_user_screenshot": waiting,
        "formal_review_generated": formal_review_generated,
        "formal_review_allowed": bool(market_close and data_complete and not waiting),
        "lifecycle_projection": decision.get("lifecycle_projection") or build_lifecycle_projection(root),
        # These are read-only same-node object projections. They are exposed to
        # the Trade Review context so the review can report Discovery coverage
        # and opportunity-layer status without becoming a Formal Decision.
        "formal_discovery": discovery_projection,
        "formal_opportunity": opportunity_projection,
        "intraday_formal_decision_index": intraday_formal_decision_index,
        "decision_learning": learning,
        "discovery_pulse_index": discovery_pulse_index,
        "hyperliquid_pulse_index": hyperliquid_pulse_index,
        "hyperliquid_contribution": hyperliquid_contribution,
        "continuous_pulse_consumption": {
            "discovery_latest": discovery_pulse_index.get("latest"),
            "hyperliquid_latest": hyperliquid_pulse_index.get("latest"),
            "discovery_record_count": discovery_pulse_index.get("record_count", 0),
            "hyperliquid_record_count": hyperliquid_pulse_index.get("record_count", 0),
            "rule": "复盘消费当日及最近合法脉冲索引；当前投影仅是最新状态，不得覆盖已形成的历史脉冲。"
        },
        "discovery_consumption_rule": "收盘Discovery与当日最近合法盘中Discovery并列消费；合法空集合不是当日Discovery不存在。",
        "hyperliquid_consumption_rule": "Hyperliquid辅助事实可服务于Discovery、观察ETF、机会ETF、实际持仓和已执行Trial；不能独立授予交易权限。",
        "same_day_review_idempotent": True,
        "review_boundary": "15:00后当天首次最终账户截图默认触发正式收盘复盘。A股显式close节点必须把15:00价格有效时点与provider后续查询/观察时间分离；provider时间晚于15:00不等于发生了盘后成交。账户事实只能来自用户或券商确认；重复截图如无账户/成交变化只做差异更新，不重复制造CASE。",
    }
    return {"event": event, "review": compact_review(review)}


def main() -> None:
    if "--compact-existing" in sys.argv[1:]:
        path = ROOT / "data/state/review_context.json"
        review = load_projection(ROOT, "data/state/review_context.json")
        if same_current(review,read_current(ROOT)):
            compact = compact_review(review)
            if compact != review:
                atomic_json_write(path,compact)
        return
    result = build(ROOT,refresh_learning="--defer-learning" not in sys.argv[1:])
    if (result["review"].get("decision_learning") or {}).get("status")=="READY" and "--defer-learning" not in sys.argv[1:]:
        # The canonical decision-context owner ran before the close review.
        # Refresh only its research summary after the same-batch audit exists.
        try:
            from build_state_context import refresh_published_learning_summary
        except ModuleNotFoundError:
            from scripts.build_state_context import refresh_published_learning_summary
        result["review"]["decision_learning"]["formal_consumer_handoff"]=refresh_published_learning_summary(ROOT)
    atomic_json_write(ROOT / "data" / "state" / "review_context.json", result["review"])
    context_only = "--context-only" in sys.argv[1:]
    if context_only:
        return
    if result["event"]["market_close"]:
        atomic_json_write(ROOT / "post_market_review" / "post_market_review_event.json", result["event"])
        # Reconcile the canonical CURRENT pointer after the close-review producer
        # has materialized the same-day closure. This only advances the derived
        # pointer and never creates a closure or invents review evidence.
        market_date = str(result["event"].get("market_date") or "").strip()
        closure_path = ROOT / "data" / "state" / f"close_review_closure_{market_date}.json"
        if market_date and closure_path.exists():
            try:
                closure = json.loads(closure_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                closure = {}
            if str(closure.get("market_date") or "") == market_date and str(closure.get("status") or "").upper() == "CLOSED":
                current_path = ROOT / "data" / "state" / "CURRENT.json"
                current = read_current(ROOT)
                pointer = {
                    "status": "CLOSED",
                    "market_date": market_date,
                    "path": str(closure_path.relative_to(ROOT)).replace("\\", "/"),
                    "formal_review_path": f"events/reviews/{market_date}.json",
                    "case_id": closure.get("case_id", ""),
                }
                if current.get("close_review_closure") != pointer:
                    current["close_review_closure"] = pointer
                    atomic_json_write(current_path, current)
    print(json.dumps({"ok": True, "market_close": result["event"]["market_close"], "status": result["event"]["status"], "close_data_status": result["event"]["close_data_contract"]["status"], "trade_output_generated": False}, ensure_ascii=False))


if __name__ == "__main__":
    main()
