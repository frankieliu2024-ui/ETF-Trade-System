from __future__ import annotations

import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

try:
    from build_stock_context import active_account_asset_codes
except ModuleNotFoundError:
    from scripts.build_stock_context import active_account_asset_codes

TZ = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "data" / "state"


def _read(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def _risk_zone(value: Any) -> str:
    """Return descriptive MASTER risk-review zones only.

    The -5%/-8% boundaries trigger review intensity. They do not create trading
    permission; -10% is an enhanced-review boundary inside RISK_CONTROL.
    """
    try:
        pct = float(value)
    except (TypeError, ValueError):
        return "UNKNOWN"
    if pct <= -8:
        return "RISK_CONTROL"
    if pct <= -5:
        return "RISK_OBSERVATION"
    return "NORMAL"


def _enhanced_risk_review(value: Any) -> bool:
    try:
        return float(value) <= -10
    except (TypeError, ValueError):
        return False


def _display(name: Any, code: Any) -> str:
    try:
        from security_display import security_display_name
    except ModuleNotFoundError:
        from scripts.security_display import security_display_name
    return security_display_name(name, code)


def _material_unreconciled_account_changes(account: dict) -> list[dict]:
    ignored = {"total_asset", "stock_market_value", "market_value", "holding_pnl", "daily_pnl", "daily_pnl_pct"}
    cutoff = datetime.now(TZ) - timedelta(minutes=30)
    rows = []
    for event in account.get("account_change_events_after_confirmed_at") or []:
        if str(event.get("reconciliation_status") or "").upper() != "UNRECONCILED_ACCOUNT_CHANGE":
            continue
        obj = str(event.get("object") or "").strip()
        if obj in ignored:
            continue
        try:
            event_time = datetime.fromisoformat(str(event.get("event_time") or event.get("occurred_at") or "").replace("Z", "+00:00"))
            if event_time.tzinfo is None:
                event_time = event_time.replace(tzinfo=TZ)
            event_time = event_time.astimezone(TZ)
        except ValueError:
            continue
        if event_time < cutoff:
            continue
        if event.get("code") and abs(float(event.get("quantity_delta") or 0)) > 0:
            rows.append(event)
        elif obj == "cash" and abs(float(event.get("amount_delta") or 0)) >= 10:
            rows.append(event)
    return rows


def _quality(row: dict) -> str:
    return str(row.get("quality_status") or row.get("status") or "").upper()


def _latest_formal_request() -> dict:
    """Return the newest durable Formal Decision parent request, if any.

    A newly ingressed parent is itself a valid idempotent wake signal. It does
    not grant permission or create an action; it only enables the formal
    decision actor to consume the request-bound facts once.
    """
    directory = ROOT / "requests" / "live_snapshot"
    candidates = []
    if not directory.exists():
        return {}
    for path in directory.glob("*.json"):
        item = _read(path, {})
        if not isinstance(item, dict):
            continue
        if str(item.get("request_type") or "").upper() != "MARKET_QUOTE_REFRESH":
            continue
        if str(item.get("task_id") or "").strip() != "ETF正式决策":
            continue
        if str(item.get("source") or "").upper() not in {
            "CHATGPT_SCHEDULED_FORMAL_ANALYSIS",
            "CHATGPT_MANUAL_FORMAL_ANALYSIS",
            "CHATGPT_MANUAL_SCHEDULED_FORMAL_ANALYSIS",
        }:
            continue
        request_id = str(item.get("request_id") or "").strip()
        requested_at = str(item.get("requested_at_beijing") or item.get("request_time_beijing") or "").strip()
        if request_id and requested_at:
            candidates.append((requested_at, request_id, item))
    if not candidates:
        return {}
    latest = max(candidates, key=lambda row: row[0])[2]
    query = _read(STATE / "query_context.json", {})
    trigger = ((query.get("decision_fact_pack") or {}).get("trigger") or {}) if isinstance(query, dict) else {}
    # A request may trigger Formal Decision only after the canonical producer
    # has bound the same request into query_context. This prevents an unrelated
    # scheduled rebuild from consuming a merely written ingress envelope.
    if str(trigger.get("request_id") or "").strip() != str(latest.get("request_id") or "").strip():
        return {}
    if str(trigger.get("requested_at_beijing") or "").strip() != str(latest.get("requested_at_beijing") or latest.get("request_time_beijing") or "").strip():
        return {}
    return latest


def _latest_trade_is_recent(account: dict, max_age_minutes: int = 45) -> bool:
    trades = [x for x in (account.get("trades") or []) if x.get("trade_time")]
    if not trades:
        return False
    try:
        latest = max(datetime.fromisoformat(str(x.get("trade_time")).replace("Z", "+00:00")) for x in trades)
        if latest.tzinfo is None:
            latest = latest.replace(tzinfo=TZ)
        latest = latest.astimezone(TZ)
    except ValueError:
        return False
    return datetime.now(TZ) - latest <= timedelta(minutes=max_age_minutes)


def _build_trigger(current: dict, account: dict, e2e: dict, equity: dict, prior: dict, ranking: dict, delta: dict, latest_decision: dict | None = None) -> dict:
    now = _now()
    e2e_status = str(e2e.get("status") or "BLOCKED").upper()
    risk = ((((e2e.get("components") or {}).get("risk") or {}).get("etf_strategy_risk_pct")))
    zone = _risk_zone(risk)
    prior_zone = str(prior.get("risk_zone") or "")
    event_type = ""
    applicable = ""
    evidence_time = str(current.get("captured_at") or account.get("updated_at") or now)
    evidence_change = ""
    formal_request = _latest_formal_request()
    formal_request_id = str(formal_request.get("request_id") or "").strip()
    prior_formal_request_id = str(prior.get("request_id") or "").strip()
    account_changes = _material_unreconciled_account_changes(account)
    if formal_request_id and formal_request_id != prior_formal_request_id:
        event_type = "FORMAL_REQUEST"
        applicable = formal_request_id
        evidence_time = str(formal_request.get("requested_at_beijing") or evidence_time)
        evidence_change = "new request-bound Formal Decision parent entered the canonical fact chain"
    elif account_changes:
        event = account_changes[-1]
        event_type = "ACCOUNT_STRUCTURE_CHANGED"
        applicable = str(event.get("object") or event.get("code") or "")
        evidence_time = str(event.get("event_time") or evidence_time)
        evidence_change = str(event.get("change_summary") or event.get("reconciliation_status") or "confirmed account change")
    elif current.get("last_trade_event_id") and current.get("last_trade_event_id") != prior.get("last_trade_event_id") and _latest_trade_is_recent(account):
        event_type = "TRADE_CONFIRMED"
        applicable = str(current.get("last_trade_event_id"))
        evidence_change = "new confirmed trade event"
    elif prior_zone and zone != prior_zone:
        event_type = "RISK_BOUNDARY_CROSSED"
        evidence_change = f"{prior_zone}→{zone}; review intensity changed only, formal permission must be re-decided by MASTER"
    elif prior.get("e2e_status") in {"DEGRADED", "BLOCKED"} and e2e_status == "READY" and prior.get("pending_trigger"):
        event_type = "E2E_RECOVERED"
        evidence_change = "E2E recovered to READY with pending trigger"
    else:
        items = delta.get("items") or []
        material = [x for x in items if x.get("decision_reassessment_required") or x.get("decision_impact")]
        if material:
            event_type = "MATERIAL_EVIDENCE_CHANGED"
            applicable = str(material[0].get("code") or "")
            evidence_change = "research evidence marked as decision-relevant"
    previous_id = str((latest_decision or {}).get("decision_id") or "") if latest_decision is not None else str((account.get("formal_action") or {}).get("decision_id") or "")
    if not event_type:
        return {
            "schema_version": "1.2", "generated_at": now, "status": "NO_NEW_TRIGGER",
            "trigger_type": "", "triggered_at": "", "applicable_object": "",
            "previous_decision_id": previous_id,
            "evidence_change": "", "evidence_time": evidence_time,
            "e2e_status": e2e_status, "requires_formal_reassessment": False,
            "pending_trigger": False, "idempotency_key": "",
            "risk_zone": zone, "enhanced_risk_review_required": _enhanced_risk_review(risk),
            "risk_zone_semantics": "REVIEW_CONTEXT_ONLY_NOT_TRADING_PERMISSION",
            "last_trade_event_id": str(current.get("last_trade_event_id") or ""),
            "request_id": formal_request_id,
            "safety_boundary": "确定性识别仅生成重评请求，不生成风险许可、金额、份额或交易动作。", "read_only": True,
        }
    previous_decision = previous_id
    key = "|".join([event_type, applicable, evidence_time[:16], previous_decision, str(current.get("last_trade_event_id") or "")])
    already = key == str(prior.get("idempotency_key") or "")
    blocked = e2e_status == "BLOCKED"
    return {
        "schema_version": "1.2", "generated_at": now,
        "status": "ALREADY_RECORDED" if already else ("PENDING" if blocked else "TRIGGERED"),
        "trigger_type": event_type, "triggered_at": "" if already else now,
        "applicable_object": applicable, "previous_decision_id": previous_decision,
        "evidence_change": evidence_change, "evidence_time": evidence_time,
        "e2e_status": e2e_status, "requires_formal_reassessment": not already,
        "pending_trigger": True if blocked or (not already and e2e_status in {"READY", "DEGRADED"}) else bool(prior.get("pending_trigger")),
        "idempotency_key": key, "risk_zone": zone, "enhanced_risk_review_required": _enhanced_risk_review(risk),
        "risk_zone_semantics": "REVIEW_CONTEXT_ONLY_NOT_TRADING_PERMISSION",
        "last_trade_event_id": str(current.get("last_trade_event_id") or ""),
        "request_id": formal_request_id,
        "safety_boundary": "确定性识别仅生成重评请求，不生成风险许可、金额、份额或交易动作。",
        "cooldown_rule": "同一正式请求只触发一次；普通10分钟行情变化不触发。",
        "read_only": True,
    }


def _execution_constraints(e2e_status: str) -> list[str]:
    constraints = []
    if e2e_status == "BLOCKED":
        constraints.append("E2E_BLOCKED_FORMAL_AMOUNT_OR_SHARE_DECISION_REQUIRES_MISSING_CRITICAL_FACT")
    return constraints


def _risk_review_context(risk_zone: str, enhanced_review: bool) -> list[str]:
    context = []
    if risk_zone == "RISK_OBSERVATION":
        context.append("MASTER_MINUS_5_RISK_REVIEW_BOUNDARY")
    elif risk_zone == "RISK_CONTROL":
        context.append("MASTER_MINUS_8_RISK_REVIEW_BOUNDARY")
    if enhanced_review:
        context.append("MASTER_MINUS_10_ENHANCED_REVIEW_BOUNDARY")
    return context


def _build_ranking(current: dict, account: dict, e2e: dict, equity: dict, prior: dict) -> dict:
    """Build a complete comparison universe without creating trading permission.

    The machine layer enumerates capital uses and data availability. It must not
    remove legal opportunities because of risk/E2E state, create a hidden risk
    state, or preselect cash/a top candidate before the MASTER decision chain.
    Risk zones are review context only; formal permission is always re-decided
    by the complete MASTER chain.
    """
    now = _now()
    e2e_status = str(e2e.get("status") or "BLOCKED").upper()
    risk = ((((e2e.get("components") or {}).get("risk") or {}).get("etf_strategy_risk_pct")))
    risk_zone = _risk_zone(risk)
    enhanced_review = _enhanced_risk_review(risk)
    constraints = _execution_constraints(e2e_status)
    review_context = _risk_review_context(risk_zone, enhanced_review)

    latest = str(current.get("latest_snapshot") or "")
    snapshot = _read(ROOT / latest, {}) if latest else {}
    rows = [x for x in (snapshot.get("rows") or []) if isinstance(x, dict) and x.get("asset_class") == "ETF"]
    memberships = active_account_asset_codes(ROOT, account)
    held_etf_codes = memberships["etf"]
    account_stock_codes = memberships["stocks"]
    held_etf_positions = {
        str(x.get("code") or x.get("symbol") or x.get("security_code")): x
        for x in account.get("positions") or []
        if str(x.get("code") or x.get("symbol") or x.get("security_code")) in held_etf_codes
    }
    held_stock_positions = [
        x for x in account.get("positions") or []
        if str(x.get("code") or x.get("symbol") or x.get("security_code")) in account_stock_codes
    ]

    comparison = [{
        "display_name": "现金", "code": None, "category": "CASH",
        "eligibility": "COMPARISON_AVAILABLE",
        "data_availability": "READY",
        "reason": "等待价值与风险缓冲属于合法资本用途；是否优于其他用途由MASTER完整判断决定。",
        "execution_constraints": constraints,
        "risk_review_context": review_context,
        "action_boundary": "不自动成为唯一主候选或0元结论",
    }]

    seen_etf_codes = set()
    for row in rows:
        code = str(row.get("symbol") or row.get("code") or "")
        if not code:
            continue
        seen_etf_codes.add(code)
        quality = _quality(row) or "UNKNOWN"
        usable = quality in {"PASS", "DEGRADED", "PARTIAL"}
        held = code in held_etf_positions
        position = held_etf_positions.get(code) or {}
        comparison.append({
            "display_name": _display(row.get("name") or position.get("name"), code),
            "code": code,
            "category": "HELD_ETF" if held else "OBSERVED_ETF",
            "eligibility": "HOLDING_COMPARISON" if held else "OPPORTUNITY_COMPARISON",
            "data_availability": quality if usable else "UNAVAILABLE",
            "data_quality_status": quality,
            "reason": (
                "当前持仓资本用途，继续比较持有、合法释放与其他用途。"
                if held else
                "观察ETF持续参加机会扫描；风险复核边界不删除候选，也不自动决定风险许可。"
            ),
            "quantity": position.get("quantity") if held else None,
            "market_value": position.get("market_value") if held else None,
            "releasable_capital_role": "CURRENT_CAPITAL_CAN_BE_EVALUATED_FOR_RELEASE" if held else None,
            "comparison_basis": ["价格/结构", "承接", "相对反馈", "风险收益", "资本占用效率"],
            "execution_constraints": constraints + ([] if usable else ["CURRENT_MARKET_EVIDENCE_UNAVAILABLE"]),
            "risk_review_context": review_context,
            "action_boundary": "数据不可用只限制基于该证据形成动作，不允许对象从正式扫描框架静默消失。",
        })

    for code, position in held_etf_positions.items():
        if code in seen_etf_codes:
            continue
        comparison.append({
            "display_name": _display(position.get("name"), code),
            "code": code,
            "category": "HELD_ETF",
            "eligibility": "HOLDING_COMPARISON",
            "data_availability": "UNAVAILABLE",
            "data_quality_status": "MISSING_FROM_LATEST_SNAPSHOT",
            "reason": "持仓ETF必须保留在资本比较全集；当前行情缺失时显式标记数据不可用。",
            "quantity": position.get("quantity"), "market_value": position.get("market_value"),
            "releasable_capital_role": "CURRENT_CAPITAL_CAN_BE_EVALUATED_FOR_RELEASE",
            "execution_constraints": constraints + ["CURRENT_MARKET_EVIDENCE_UNAVAILABLE"],
            "risk_review_context": review_context,
            "action_boundary": "不得因行情缺失静默删除持仓。",
        })

    for position in held_stock_positions:
        code = str(position.get("code") or "")
        comparison.append({
            "display_name": _display(position.get("name"), code),
            "code": code,
            "category": "ACCOUNT_STOCK",
            "eligibility": "CAPITAL_USE_COMPARISON",
            "data_availability": "ACCOUNT_FACT_READY",
            "reason": "账户个股属于当前资本用途，参与下一单位资本与可释放资本比较；不因ETF机会自动卖出。",
            "quantity": position.get("quantity"), "market_value": position.get("market_value"),
            "releasable_capital_role": "CURRENT_CAPITAL_CAN_BE_EVALUATED_FOR_RELEASE",
            "execution_constraints": constraints,
            "risk_review_context": review_context,
            "action_boundary": "旧仓卖出与新机会买入必须分别通过各自MASTER完整决策链。",
        })

    return {
        "schema_version": "1.2", "generated_at": now, "as_of": current.get("captured_at") or now,
        "e2e_status": e2e_status, "risk_zone": risk_zone,
        "risk_zone_semantics": "REVIEW_CONTEXT_ONLY_NOT_TRADING_PERMISSION",
        "enhanced_risk_review_required": enhanced_review,
        "risk_review_context": review_context,
        "top_candidate": None,
        "candidate_selection_status": "ENUMERATED_FOR_MASTER_COMPARISON",
        "analysis_ready": bool(comparison),
        "next_unit_capital_use": "由ChatGPT按MASTER对现金、全部持仓ETF、全部观察ETF、账户个股及可释放资本重新比较；机器不预选唯一主候选。",
        "ordered_candidates": comparison,
        "comparison_universe": comparison,
        "excluded_candidates": [],
        "execution_constraints": constraints,
        "key_reason": "机器层已枚举完整资本比较全集；候选选择、风险许可、金额和份额仍由MASTER正式判断。数据或执行限制只标记可用范围，不把分析状态改写为未准备好。",
        "previous_top_candidate": prior.get("top_candidate"),
        "order_semantics": "ENUMERATION_ONLY_NOT_RANKING",
        "read_only": True,
        "safety_boundary": "资本比较不替代唯一主候选；风险区间不自动生成风险许可；本状态不自动生成Trial、Confirm、金额、卖出份额或订单。",
    }


def build(root: Path = ROOT) -> dict:
    current = _read(root / "data/state/CURRENT.json", {})
    account = _read(root / "data/state/account_fact.json", {})
    e2e = _read(root / "data/state/e2e_status.json", {})
    equity = _read(root / "data/state/etf_strategy_equity.json", {})
    delta = _read(root / "data/state/research_evidence_delta.json", {})
    prior_trigger = _read(root / "data/state/decision_trigger.json", {})
    prior_ranking = _read(root / "data/state/capital_efficiency_ranking.json", {})
    ranking = _build_ranking(current, account, e2e, equity, prior_ranking)
    try:
        from decision_trade_link import latest_formal_completion
    except ModuleNotFoundError:
        from scripts.decision_trade_link import latest_formal_completion
    latest_decision = latest_formal_completion(root, str(current.get("market_date") or ""))
    trigger = _build_trigger(current, account, e2e, equity, prior_trigger, ranking, delta, latest_decision)
    binding = {"market_date":current.get("market_date"),"source_snapshot":current.get("latest_snapshot"),
               **{k:current.get(k) for k in ("account_snapshot_id","account_snapshot_version","account_fact_updated_at")}}
    ranking.update(binding)
    trigger.update(binding)
    _write(root / "data/state/decision_trigger.json", trigger)
    _write(root / "data/state/capital_efficiency_ranking.json", ranking)
    return {"decision_trigger": trigger, "capital_efficiency_ranking": ranking}


if __name__ == "__main__":
    print(json.dumps(build(), ensure_ascii=False))
