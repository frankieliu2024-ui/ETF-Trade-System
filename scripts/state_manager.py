from __future__ import annotations

import copy
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from market_quote_router import build_market_quote_context
except ModuleNotFoundError:
    from scripts.market_quote_router import build_market_quote_context
try:
    from rules_version import current_rule_version
except ModuleNotFoundError:
    from scripts.rules_version import current_rule_version
try:
    from lifecycle_state import build_lifecycle_projection
    from context_read_projection import read_market_projection, read_phase4_projection
except ModuleNotFoundError:
    from scripts.lifecycle_state import build_lifecycle_projection
    from scripts.context_read_projection import read_market_projection, read_phase4_projection


VALID_NODE_STATUS = {"READY", "DEGRADED", "BLOCKED", "NON_TRADING_DAY"}
EVENT_TYPES = {
    "TRADE_EXECUTED", "ACCOUNT_UPDATED", "DATA_ERROR", "SYSTEM_ERROR",
    "RULE_VERSION_CHANGE", "MANUAL_OVERRIDE",
}


class StateConflictError(RuntimeError):
    """Raised when a write would overwrite a file changed since it was read."""


def root_from_env() -> Path:
    return Path(os.environ.get("ETF_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def formal_discovery_candidates(formal_discovery: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Return Discovery candidates from both persisted schema generations.

    The producer currently persists candidates under ``discovery.candidates``;
    older callers used the flat ``candidates`` field. Consumers must normalize
    at the boundary so a valid Discovery is never projected as empty.
    """
    if not isinstance(formal_discovery, dict):
        return []
    nested = formal_discovery.get("discovery")
    nested = nested if isinstance(nested, dict) else {}
    holdings = {str(item.get("code") or "") for item in
                (formal_discovery.get("holding_reviews") or nested.get("holding_reviews") or [])
                if isinstance(item, dict)}
    flat = formal_discovery.get("candidates")
    rows = flat if isinstance(flat, list) else nested.get("candidates")
    return [item for item in rows or [] if isinstance(item, dict)
            and str(item.get("code") or "") not in holdings
            and str((item.get("management_review") or {}).get("object_role") or item.get("object_role") or "").upper() != "HOLDING"
            and item.get("category") != "HOLDING_EVIDENCE_REVIEW"]


def atomic_json_write(path: Path, value: Any, expected_sha256: str | None = None) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    if expected_sha256 is not None:
        current = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""
        if current != expected_sha256:
            raise StateConflictError(f"write conflict: {path}")
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def default_current() -> dict[str, Any]:
    return {
        "market_date": "", "latest_valid_node": "", "captured_at": "", "node_status": "NON_TRADING_DAY",
        "latest_snapshot": "", "snapshot_commit": "", "superseded_nodes": [], "data_freshness": {},
        "account_fact": {"status": "MISSING", "updated_at": "", "source": ""}, "needs_account_update": True,
        "last_trade_event_id": "", "rules_version": "", "generated_at": "",
    }


def read_json(path: Path, fallback: Any) -> Any:
    if not path.exists():
        return fallback
    raw = path.read_text(encoding="utf-8")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        if raw.endswith("\\n"):
            return json.loads(raw[:-2] + "\n")
        if path.name == "runtime_health.json" and "Extra data" in str(exc):
            decoder = json.JSONDecoder()
            index = 0
            last = None
            while index < len(raw):
                while index < len(raw) and raw[index].isspace():
                    index += 1
                if index >= len(raw):
                    break
                value, end = decoder.raw_decode(raw, index)
                last = value
                index = end
            if last is not None:
                return last
        raise



def read_json_checked(path: Path, fallback: Any) -> tuple[Any, str]:
    """Read JSON with an auditable result; never collapse read failure into empty data."""
    if not path.exists():
        return fallback, "NOT_FOUND"
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return fallback, "READ_UNVERIFIED"
    if raw == "":
        # A zero-byte JSON read cannot prove that the canonical object is empty.
        # Treat it as an unverified transport/read result so consumers re-read the
        # same source instead of projecting a false missing/empty state.
        return fallback, "READ_UNVERIFIED"
    try:
        return json.loads(raw), "READ_OK"
    except json.JSONDecodeError:
        return fallback, "INVALID_CONTENT"

def read_current(root: Path | None = None) -> dict[str, Any]:
    root = root or root_from_env()
    current = default_current()
    current.update(read_json(root / "data" / "state" / "CURRENT.json", {}))
    if not isinstance(current.get("data_freshness"), dict):
        current["data_freshness"] = {}
    if not isinstance(current.get("superseded_nodes"), list):
        current["superseded_nodes"] = []
    return current


def read_account_fact(root: Path | None = None) -> dict[str, Any]:
    root = root or root_from_env()
    default = {"updated_at": "", "source": "BROKER_SCREENSHOT", "status": "MISSING", "total_asset": None, "cash": None, "positions": [], "orders": [], "trades": []}
    fact = read_json(root / "data" / "state" / "account_fact.json", default)
    default.update(fact)
    if default["status"] not in {"MISSING", "STALE", "VALID", "CONFLICT"}:
        raise ValueError("invalid account_fact.status")
    return default


def update_current(*, root: Path | None = None, market_date: str, node: str, captured_at: str, latest_snapshot: str = "", snapshot_commit: str = "", node_status: str = "READY", data_freshness: dict[str, Any] | None = None, expected_sha256: str | None = None) -> dict[str, Any]:
    if node_status not in VALID_NODE_STATUS:
        raise ValueError(f"invalid node_status: {node_status}")
    root = root or root_from_env()
    current = read_current(root)
    account = read_account_fact(root)
    previous_node = current.get("latest_valid_node", "")
    previous_date = current.get("market_date", "")
    is_valid = node_status in {"READY", "DEGRADED"}
    if is_valid and previous_node and (previous_date, previous_node) != (market_date, node):
        superseded = current.setdefault("superseded_nodes", [])
        entry = {"node": previous_node, "market_date": previous_date, "superseded_at": now_utc()}
        if entry not in superseded:
            superseded.append(entry)
    if is_valid:
        current.update({"market_date": market_date, "latest_valid_node": node, "captured_at": captured_at, "latest_snapshot": latest_snapshot, "snapshot_commit": snapshot_commit})
    current["node_status"] = node_status
    current["data_freshness"] = data_freshness or current.get("data_freshness", {})
    current["account_fact"] = {k: account.get(k, "") for k in (
        "status", "updated_at", "source", "cash",
        "reserved_cash_for_settlement", "deployable_cash",
        "settlement_constraint_status",
    )}
    current["settlement_obligations"] = account.get("settlement_obligations") or []
    current["reserved_cash_for_settlement"] = account.get("reserved_cash_for_settlement", 0)
    current["deployable_cash"] = account.get("deployable_cash")
    current["needs_account_update"] = account["status"] != "VALID"
    version = current_rule_version(root)
    if version:
        current["rules_version"] = version
    formal_action = account.get("formal_action") or {}
    if str(formal_action.get("execution_status") or "").upper() == "EXECUTED" and formal_action.get("last_executed_event_id"):
        current["last_trade_event_id"] = str(formal_action.get("last_executed_event_id"))
    current["generated_at"] = now_utc()
    atomic_json_write(root / "data" / "state" / "CURRENT.json", current, expected_sha256)
    return current


def event_id(event_type: str, source: str, payload: dict[str, Any]) -> str:
    if event_type not in EVENT_TYPES:
        raise ValueError(f"invalid event_type: {event_type}")
    body = canonical({"event_type": event_type, "source": source, "payload": payload})
    return "evt_" + hashlib.sha256(body.encode("utf-8")).hexdigest()[:24]


def append_event(*, root: Path | None = None, event_type: str, source: str, payload: dict[str, Any], git_commit: str = "", explicit_event_id: str | None = None) -> tuple[dict[str, Any], bool]:
    root = root or root_from_env()
    path = root / "events" / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    eid = explicit_event_id or event_id(event_type, source, payload)
    existing: dict[str, dict[str, Any]] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                record = json.loads(line)
                existing[record["event_id"]] = record
    if eid in existing:
        return existing[eid], False
    record = {"event_id": eid, "event_type": event_type, "created_at": now_utc(), "source": source, "payload": payload, "git_commit": git_commit}
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(canonical(record) + "\n")
    if event_type == "TRADE_EXECUTED":
        current = read_current(root)
        current["last_trade_event_id"] = eid
        current["generated_at"] = now_utc()
        atomic_json_write(root / "data" / "state" / "CURRENT.json", current)
    return record, True


def build_dashboard_candidate(root: Path | None = None) -> dict[str, Any]:
    root = root or root_from_env()
    current = read_current(root)
    account = read_account_fact(root)
    return {
        "generated_at": now_utc(), "source": "Codex state layer", "current_risk_state": "FACTUAL_PROJECTION_READY",
        "current_node": current.get("latest_valid_node", ""), "node_status": current.get("node_status", "NON_TRADING_DAY"),
        "current_candidate": None, "data_status": current.get("data_freshness", {}), "account_fact_status": account["status"],
        "needs_account_update": account["status"] != "VALID", "manual_confirmation_required": False, "write_target": "dashboard_projection",
        "prohibited_outputs": ["trade_amount", "buy_action", "sell_action", "order"],
    }


def evaluate_context_freshness(root: Path, current: dict[str, Any]) -> dict[str, Any]:
    freshness = dict(current.get("data_freshness") or {})
    raw = freshness.get("captured_at_beijing") or freshness.get("captured_at") or current.get("captured_at", "")
    try:
        captured = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if captured.tzinfo is None:
            captured = captured.replace(tzinfo=timezone.utc)
        age_seconds = max(0, int((datetime.now(timezone.utc) - captured.astimezone(timezone.utc)).total_seconds()))
    except (TypeError, ValueError):
        age_seconds = None
    policy = read_json(root / "config" / "runtime_policy.json", {})
    fresh_max = int(policy.get("fresh_max_age_seconds", 900))
    degraded_max = int(policy.get("degraded_max_age_seconds", 1500))
    if age_seconds is None:
        status = "STALE"
    elif age_seconds <= fresh_max:
        status = "FRESH"
    elif age_seconds <= degraded_max:
        status = "DEGRADED"
    else:
        status = "STALE"
    freshness.update({"status": status, "age_seconds": age_seconds, "fresh_max_age_seconds": fresh_max, "degraded_max_age_seconds": degraded_max})
    return freshness


def project_market_evidence_status(
    root: Path, current: dict[str, Any], freshness: dict[str, Any], as_of: datetime,
) -> dict[str, Any]:
    """A verified same-day A-share close is evidence, never a fresh live quote."""
    if current.get("node_status") != "READY" or str(current.get("latest_valid_node") or "").lower() not in {"close", "1500"}:
        return freshness
    # The review builder calls state_manager; import its read-only close proof
    # only here, after initialization, rather than copying the close contract.
    try:
        from build_post_market_review import build_close_data_contract
    except ModuleNotFoundError:
        from scripts.build_post_market_review import build_close_data_contract
    if as_of.tzinfo is None:
        return freshness
    # Use market-local dates, not the runner's UTC date or a provider timestamp.
    cutoff = as_of.astimezone(timezone(timedelta(hours=8)))
    if current.get("market_date") != cutoff.date().isoformat():
        return freshness
    proof = build_close_data_contract(root, current)
    if not proof["verified_session_close"]:
        return freshness
    try:
        current_at, snapshot_at, effective_at, provider_at = (
            datetime.fromisoformat(str(raw).replace("Z", "+00:00")) for raw in (
                current.get("captured_at"),
                proof["snapshot_captured_at_beijing"],
                proof["effective_market_time_beijing"],
                proof["provider_observation_time_max_beijing"],
            )
        )
        if not (effective_at <= snapshot_at == current_at <= cutoff and provider_at <= cutoff):
            return freshness
    except (ValueError, TypeError):
        return freshness
    return {
        **freshness,
        "status": "VERIFIED_SESSION_CLOSE",
        "capture_freshness_status": freshness.get("status"),
        "effective_market_time_beijing": proof["effective_market_time_beijing"],
        "snapshot_captured_at_beijing": proof["snapshot_captured_at_beijing"],
        "close_evidence_snapshot": proof["latest_snapshot"],
        "is_intraday_live_quote": False,
    }


def build_research_evidence_summary(root: Path) -> dict[str, Any]:
    research = read_json(root / "data" / "state" / "research_context.json", {"status": "MISSING", "read_only": True})
    relative = read_json(root / "data" / "state" / "relative_strength.json", {"items": [], "read_only": True})
    delta = read_json(root / "data" / "state" / "research_evidence_delta.json", {"items": [], "read_only": True})
    skfolio_risk = read_json(root / "data" / "state" / "skfolio_risk_evidence.json", {"status": "MISSING", "decision_eligible": False, "trade_signal": None, "read_only": True})
    current = read_current(root)
    valid_relative = bool(current.get("latest_snapshot") and relative.get("source_snapshot")==current.get("latest_snapshot")
                          and relative.get("market_date")==current.get("market_date"))
    valid_delta = bool(valid_relative and delta.get("source_snapshot")==relative.get("source_snapshot")
                       and delta.get("market_date")==relative.get("market_date") and delta.get("as_of_beijing")==relative.get("as_of_beijing"))
    delta_map = {str(x.get("code")): x for x in (delta.get("items") or []) if x.get("code")} if valid_delta else {}

    items = []
    for row in (relative.get("items") or []) if valid_relative else []:
        code = str(row.get("code") or "")
        name = str(row.get("name") or "")
        if not code:
            continue
        d = delta_map.get(code) or {}
        items.append({
            "display_name": f"{name}（{code}）" if name else code, "code": code, "name": name,
            "close_return_pct": row.get("close_return_pct"),
            "descriptive_daily_return_rank": row.get("rank"),
            "vs_universe_median_pct_points": row.get("vs_universe_median_pct_points"),
            "vs_shanghai_pct_points": row.get("vs_shanghai_pct_points"), "vs_chinext_pct_points": row.get("vs_chinext_pct_points"), "vs_star50_pct_points": row.get("vs_star50_pct_points"),
            "recent_slope_pct_per_10m": row.get("recent_slope_pct_per_10m"), "sampling_coverage": row.get("sampling_coverage"),
            "evidence_delta": d.get("delta_from_prior_research_node", {}),
            "comparison_dimensions": d.get("comparison_dimensions", []),
            "capital_efficiency_score": None,
        })
    return {
        "status": "READY" if valid_relative and items else "MISSING_SAME_BATCH", "market_date": current.get("market_date"),
        "source_snapshot": relative.get("source_snapshot") if valid_relative else None,
        "as_of_beijing": relative.get("as_of_beijing") if valid_relative else None,
        "evidence_time_semantics": delta.get("evidence_time_semantics", "UNKNOWN") if valid_delta else "NO_SAME_NODE_DELTA",
        "prior_research_as_of_beijing": delta.get("prior_as_of_beijing", "") if valid_delta else "", "etf_evidence": items,
        "coverage_scope": relative.get("coverage_scope") if valid_relative else None,
        "observed_etf_count": relative.get("observed_etf_count") if valid_relative else None,
        "configured_etf_count": relative.get("configured_etf_count") if valid_relative else None,
        "historical_research_source": {"path":"data/state/research_context.json","market_date":research.get("market_date"),"status":research.get("status"),"boundary":"historical research is not the current relative-strength node"},
        "skfolio_risk_evidence": skfolio_risk,
        "historical_evidence_status": "ACCUMULATING" if research.get("status") == "READY" else "INSUFFICIENT_OR_MISSING",
        "use_in_current_decision": bool(valid_relative and items),
        "interpretation_rule": "盘中优先解释相对上一研究节点真正新增、增强或减弱的证据，并结合价格结构、成交承接、生命周期和风险收益进行统一比较；当日收益排名仅为描述维度，不是资本效率排名。",
        "output_rule": "正式输出若研究证据变化能改变候选比较、机会状态、金额、持仓资本效率、0元主因或最大风险，应自然语言说明变化；无决策影响时不重复陈列全部指标。",
        "capital_efficiency_rule": "不生成综合资本效率分数或机械排名。不同ETF表达不同风险因子；下一单位资本效率由多维研究证据与MASTER完整决策链共同判断。",
        "master_feedback_rule": "当前研究证据可直接改善MASTER执行时的分析；只有经过MASTER第8.1规定审查的高质量专项研究，或多个真实CASE反复暴露的同类问题，才进入MASTER维护。机器不得自动修改MASTER。",
        "optimization_principle": "系统不追求完美交易系统。只保留能够改善事前收益效率、风险边界、执行质量或复盘学习的复杂度；在可接受风险范围内实现可实现收益最大化。",
        "read_only": True,
    }


def _snapshot_rows(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    rows = snapshot.get("rows") if isinstance(snapshot, dict) else []
    return [x for x in (rows or []) if isinstance(x, dict)]


def build_data_quality_summary(snapshot: dict[str, Any]) -> dict[str, Any]:
    out = {"pass_count": 0, "degraded_count": 0, "failed_count": 0, "stale_count": 0, "failed_objects": [], "degraded_objects": [], "stale_objects": [], "read_only": True}
    for row in _snapshot_rows(snapshot):
        code = str(row.get("symbol") or row.get("thscode") or "")
        label = f"{row.get('name')}（{code}）" if row.get("name") else code
        status = str(row.get("quality_status") or row.get("status") or "").upper()
        if status == "PASS": out["pass_count"] += 1
        elif status in {"FAILED", "FAIL"}: out["failed_count"] += 1; out["failed_objects"].append(label)
        elif status in {"DEGRADED", "PARTIAL"}: out["degraded_count"] += 1; out["degraded_objects"].append(label)
        if status == "STALE" or str(row.get("freshness") or "").upper() == "STALE": out["stale_count"] += 1; out["stale_objects"].append(label)
    out["source"] = "latest_snapshot_rows"
    return out


def build_analysis_coverage(root: Path, snapshot: dict[str, Any], account: dict[str, Any], quality: dict[str, Any]) -> dict[str, Any]:
    universe = read_json(root / "config" / "market" / "etf_monitor_universe.json", {})
    etfs = {str(x.get("code")) for x in universe.get("objects", []) if x.get("code")}
    expected_indices = {"000001", "000688", "399006"}
    rows = _snapshot_rows(snapshot)
    by_code = {str(x.get("symbol") or ""): x for x in rows}
    stocks_ctx = read_json(root / "data" / "state" / "stock_market_context.json", {})
    try:
        from build_stock_context import active_account_asset_codes
    except ModuleNotFoundError:
        from scripts.build_stock_context import active_account_asset_codes
    memberships = active_account_asset_codes(root, account)
    held = memberships["etf"]
    stocks = memberships["stocks"]
    def usable(row): return bool(row) and str(row.get("quality_status") or row.get("status") or "").upper() not in {"FAILED", "FAIL"}
    observed = etfs - held
    # Use the same configured monitoring identities and same snapshot as the
    # coverage count. A missing quote does not remove an observation identity.
    names = {str(x.get("code")): str(x.get("name") or "") for x in universe.get("objects", []) if x.get("code")}
    observed_objects = []
    for code in sorted(observed):
        quote = by_code.get(code) or {}
        observed_objects.append({
            "code": code, "name": names.get(code) or code,
            "quote_quality": quote.get("quality_status") or quote.get("status") or "UNAVAILABLE",
            "quote_as_of_beijing": quote.get("as_of_beijing") or "",
            "source": "ETF_MONITOR_UNIVERSE_MINUS_CONFIRMED_HOLDINGS",
        })
    missing_held_etfs = sorted(code for code in held if code not in by_code)
    stock_objects = stocks_ctx.get("objects") or {}
    missing_account_stocks = sorted(
        code for code in stocks
        if str((stock_objects.get(code) or {}).get("quality_status") or "").upper() not in {"PASS", "DEGRADED"}
    )
    missing = sorted((etfs | held | expected_indices) - set(by_code))
    status = "INCOMPLETE" if (missing or missing_account_stocks) else ("DEGRADED" if quality["failed_count"] or quality["degraded_count"] or quality["stale_count"] else "COMPLETE")
    core_rows = [x for x in rows if x.get("asset_class") in {"ETF", "A_SHARE_INDEX"}]
    core_pass = sum(str(x.get("quality_status") or "").upper() == "PASS" for x in core_rows)
    core_failed = sum(str(x.get("quality_status") or "").upper() in {"FAILED", "FAIL"} for x in core_rows)
    core_degraded = sum(str(x.get("quality_status") or "").upper() in {"DEGRADED", "PARTIAL"} for x in core_rows)
    account_stock_pass = sum(str((stock_objects.get(x) or {}).get("quality_status") or "").upper() == "PASS" for x in stocks)
    account_stock_failed = sum(str((stock_objects.get(x) or {}).get("quality_status") or "").upper() in {"FAILED", "FAIL"} for x in stocks)
    return {"indices_total": len(expected_indices), "indices_available": sum(usable(x) for x in rows if x.get("asset_class") == "A_SHARE_INDEX"), "held_etfs_total": len(held), "held_etfs_available": sum(usable(by_code.get(x)) for x in held), "observed_etfs_total": len(observed), "observed_etf_objects": observed_objects, "observed_etfs_available": sum(usable(by_code.get(x)) for x in observed), "account_stocks_total": len(stocks), "account_stocks_available": sum(str((stock_objects.get(x) or {}).get("quality_status") or "").upper() in {"PASS", "DEGRADED"} for x in stocks), "core_market_pass": core_pass, "core_market_failed": core_failed, "core_market_degraded": core_degraded, "account_stock_market_pass": account_stock_pass, "account_stock_market_failed": account_stock_failed, "cash_available": account.get("cash") is not None, "failed_objects": quality["failed_objects"], "degraded_objects": quality["degraded_objects"] + quality["stale_objects"], "missing_objects": missing, "missing_held_etfs": missing_held_etfs, "missing_account_stocks": missing_account_stocks, "coverage_status": status, "read_only": True}


def build_scheduled_pulse_health(root: Path, current: dict[str, Any]) -> dict[str, Any]:
    runtime = read_json(root / "data" / "state" / "runtime_health.json", {})
    value = runtime.get("scheduled_pulse_health")
    if isinstance(value, dict): return value
    scheduled = str(runtime.get("scheduled_for") or "")
    trigger = str(runtime.get("trigger_mode") or "").upper()
    observed = [scheduled] if scheduled and ("SCHEDULE" in trigger or scheduled.startswith("cron:")) else []
    return {"expected_slots": [], "observed_slots": observed, "missing_slots": [], "status": "WARNING" if current.get("market_date") and not observed else "UNKNOWN", "observation_basis": "仅当前runtime记录，未调用Actions API，无法区分cron未触发与触发后未产出。", "read_only": True}


def build_point_in_time_summary(current: dict[str, Any], account: dict[str, Any], snapshot: dict[str, Any], generated_at: str, latest_decision: dict | None = None) -> dict[str, Any]:
    account_time = str(account.get("updated_at") or "")
    formal_action = account.get("formal_action") if isinstance(account.get("formal_action"), dict) else {}
    formal_time = str((latest_decision if latest_decision is not None else formal_action).get("decision_time") or "")
    relation = "NO_FORMAL_DECISION_TIME"
    if formal_time and account_time:
        try:
            relation = (
                "ACCOUNT_FACT_AFTER_FORMAL_DECISION_REQUIRES_REASSESSMENT"
                if _parse_beijing_time(account_time) > _parse_beijing_time(formal_time)
                else "ACCOUNT_FACT_NOT_AFTER_FORMAL_DECISION"
            )
        except TypeError:
            relation = "UNCOMPARABLE_TIME"
    return {
        "account_fact_time": account_time,
        "market_snapshot_time": str(snapshot.get("captured_at_beijing") or snapshot.get("captured_at") or current.get("captured_at") or ""),
        "market_phase": snapshot.get("market_phase") or (current.get("data_freshness") or {}).get("market_phase") or "",
        "context_generated_time": generated_at,
        "latest_formal_decision_time": formal_time,
        "account_fact_decision_relation": relation,
        "account_fact_requires_formal_reassessment": relation == "ACCOUNT_FACT_AFTER_FORMAL_DECISION_REQUIRES_REASSESSMENT",
        "source_separation": "账户事实时间、正式决策时间、行情provider时间和context生成时间分别保留；截图时间不得冒充行情时间。",
        "read_only": True,
    }


def build_formal_action_summary(account: dict[str, Any], latest_decision: dict | None = None) -> dict[str, Any]:
    value = account.get("formal_action") or account.get("last_formal_decision")
    if latest_decision is not None and not latest_decision.get("decision_id"):
        return {"status": (latest_decision or {}).get("status") or "NOT_PROVIDED",
                "execution_status": "UNKNOWN", "read_only": True}
    if latest_decision and latest_decision.get("status") == "FROZEN_COMPLETION":
        if not isinstance(value, dict) or value.get("decision_id") != latest_decision.get("decision_id") or value.get("decision_time") != latest_decision.get("decision_time"):
            # Do not relabel the old action as the latest judgment.
            return {**latest_decision, "execution_status": "UNKNOWN", "read_only": True,
                    "account_action_projection_status": "NOT_CURRENT"}
    if not isinstance(value, dict): return {"status": "NOT_PROVIDED", "execution_status": "UNKNOWN", "preserve_rule": "普通账户同步不擦除最近正式决策。", "read_only": True}
    return {**value, "read_only": True}


def _parse_beijing_time(value: object) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
    return dt.astimezone(timezone(timedelta(hours=8)))


def _latest_formal_review_risk(root: Path) -> dict[str, Any]:
    directory = root / "events" / "reviews"
    candidates: list[tuple[datetime, dict[str, Any]]] = []
    if directory.exists():
        for path in directory.glob("*.json"):
            event = read_json(path, {})
            review = event.get("review") or event.get("formal_review") or {}
            fact = review.get("etf_strategy_known_net") or {}
            try:
                risk = float(fact.get("etf_strategy_risk_rate_pct"))
            except (TypeError, ValueError):
                continue
            updated = _parse_beijing_time(event.get("updated_at_beijing") or event.get("account_updated_at"))
            if updated is None:
                continue
            equity = fact.get("known_net_strategy_equity")
            try:
                equity = float(equity) if equity is not None else None
            except (TypeError, ValueError):
                equity = None
            candidates.append((updated, {"risk_pct": risk, "equity": equity, "updated_at": updated.isoformat(timespec="seconds"), "market_date": event.get("market_date") or review.get("market_date"), "source": str(path.relative_to(root)).replace("\\", "/")}))
    return max(candidates, key=lambda x: x[0])[1] if candidates else {}


def build_etf_strategy_risk_metrics(root: Path) -> dict[str, Any]:
    """Build risk metrics from canonical review facts or a fresh reconstruction.

    Dashboard text is a human-readable projection and is never a machine risk source.
    """
    equity = read_json(root / "data" / "state" / "etf_strategy_equity.json", {})
    summary = equity.get("summary") or {}
    account = read_account_fact(root)
    try:
        from build_stock_context import active_account_asset_codes, normalize_code, position_metric
    except ModuleNotFoundError:
        from scripts.build_stock_context import active_account_asset_codes, normalize_code, position_metric
    memberships = active_account_asset_codes(root, account)
    etf_float = sum(
        position_metric(p, "pnl", "holding_pnl")
        for p in (account.get("positions") or [])
        if normalize_code(p.get("code") or p.get("symbol") or p.get("security_code")) in memberships["etf"]
    )
    capital = float(summary.get("starting_etf_strategy_capital") or 200000)
    reconstruction_risk = summary.get("current_strategy_return_pct_gross", summary.get("known_net_current_strategy_return_pct"))
    reconstruction_as_of = str(equity.get("as_of_transaction_date") or summary.get("as_of_transaction_date") or equity.get("replay_cutoff") or "")
    current = read_json(root / "data" / "state" / "CURRENT.json", {})
    current_market_date = str(current.get("market_date") or "")
    canonical_risk = read_json(root / "data" / "state" / "skfolio_risk_evidence.json", {})
    canonical_risk_status = str(canonical_risk.get("status") or "").upper()
    canonical_alignment = str(canonical_risk.get("data_alignment") or "").upper()
    if canonical_risk_status == "DEGRADED" and canonical_alignment != "ALIGNED_WITH_CURRENT_MARKET_DATE" and summary.get("current_strategy_return_pct_gross") is None:
        return {
            "etf_strategy_risk_pct": None,
            "risk_source": "data/state/skfolio_risk_evidence.json",
            "risk_source_updated_at": canonical_risk.get("generated_at"),
            "reconstruction_risk_pct": reconstruction_risk,
            "reconstruction_as_of_transaction_date": reconstruction_as_of,
            "reconstruction_fresh_for_market_date": False,
            "risk_data_end": canonical_risk.get("risk_data_end"),
            "current_market_date": canonical_risk.get("current_market_date") or current_market_date,
            "data_alignment": canonical_risk.get("data_alignment"),
            "decision_block_reason": canonical_risk.get("decision_block_reason") or "risk_history_not_aligned_to_current_market_date",
            "etf_holding_unrealized_pct": round(etf_float / capital * 100.0, 2),
            "etf_drawdown_from_high_pct": summary.get("known_net_current_drawdown_pct"),
            "equity_data_quality": "RISK_EVIDENCE_STALE_FOR_CURRENT_MARKET_DATE",
            "strategy_equity_known_net": summary.get("known_net_current_strategy_equity"),
            "high_watermark": summary.get("known_net_high_watermark", capital),
            "fee_status": summary.get("fee_status", ""),
            "interpretation": "当前风险历史未覆盖当前市场日期；Dashboard只显示降级状态，不投影陈旧风险率。",
            "read_only": True,
        }
    # Strategy risk is dated to the latest confirmed account/trade fact.
    # A newer intraday market date alone does not invalidate the last valid
    # gross reconstruction when no new account or transaction fact exists.
    # A broker screenshot may advance the account display date without
    # introducing a new trade or cash-flow fact.  In that case the latest
    # canonical Gross replay remains the valid risk owner; only a newer
    # transaction/cash fact requires the replay to catch up.
    account_trade_fact_date = str(
        account.get("trade_fact_as_of")
        or account.get("transaction_fact_as_of")
        or ""
    )
    no_new_trade_observed = bool(account.get("no_new_trade_observed"))
    if no_new_trade_observed and not account_trade_fact_date:
        risk_fact_date = reconstruction_as_of
    else:
        risk_fact_date = str(
            account_trade_fact_date
            or account.get("last_confirmed_market_date")
            or current_market_date
            or ""
        )
    reconstruction_fresh = bool(
        reconstruction_risk is not None
        and reconstruction_as_of
        and risk_fact_date
        and reconstruction_as_of >= risk_fact_date
    )
    formal = _latest_formal_review_risk(root)
    if "current_strategy_return_pct_gross" not in summary and formal.get("risk_pct") is not None:
        risk_pct = round(float(formal["risk_pct"]), 2)
        risk_source = formal.get("source")
        risk_source_updated_at = formal.get("updated_at")
        strategy_equity = formal.get("equity") if formal.get("equity") is not None else summary.get("known_net_current_strategy_equity")
        risk_data_quality = "FORMAL_REVIEW_PRIMARY; RECONSTRUCTION_AUXILIARY"
    elif reconstruction_fresh:
        risk_pct = round(float(reconstruction_risk), 2)
        risk_source = "data/state/etf_strategy_equity.json"
        risk_source_updated_at = equity.get("generated_at")
        strategy_equity = summary.get("current_gross_strategy_equity")
        risk_data_quality = summary.get("known_net_equity_data_quality") or summary.get("equity_coverage_status")
    else:
        # Keep the canonical Gross owner visible when the latest valuation is
        # pending, but expose the freshness limitation explicitly.  A missing
        # value is reserved for the case where no Gross reconstruction exists;
        # Dashboard/old Known-net evidence must never fill that gap.
        gross_reconstruction = summary.get("current_strategy_return_pct_gross")
        risk_pct = round(float(gross_reconstruction), 2) if gross_reconstruction is not None else None
        risk_source = "data/state/etf_strategy_equity.json" if gross_reconstruction is not None else ""
        risk_source_updated_at = equity.get("generated_at") if gross_reconstruction is not None else ""
        strategy_equity = summary.get("current_gross_strategy_equity") if gross_reconstruction is not None else summary.get("known_net_current_strategy_equity")
        risk_data_quality = "DEGRADED_PENDING_LATEST_VALUATION" if gross_reconstruction is not None else "RISK_FACT_UNAVAILABLE"
    return {
        "etf_strategy_risk_pct": risk_pct,
        "risk_source": risk_source,
        "risk_source_updated_at": risk_source_updated_at,
        "reconstruction_risk_pct": reconstruction_risk,
        "reconstruction_as_of_transaction_date": reconstruction_as_of,
        "reconstruction_fresh_for_market_date": reconstruction_fresh,
        "etf_holding_unrealized_pct": round(etf_float / capital * 100.0, 2),
        "etf_drawdown_from_high_pct": summary.get("known_net_current_drawdown_pct"),
        "equity_data_quality": risk_data_quality,
        "strategy_equity_known_net": strategy_equity,
        "high_watermark": summary.get("known_net_high_watermark", capital),
        "fee_status": summary.get("fee_status", ""),
        "interpretation": "唯一ETF策略风险率决定风险区间；正式review优先，合格且新鲜的canonical reconstruction仅在无正式review时使用；Dashboard仅作人类projection。持仓浮盈亏率与高水位回撤率只解释持仓压力和近期改善/恶化。",
        "read_only": True,
    }




def build_account_funding_summary(account: dict[str, Any]) -> dict[str, Any]:
    return {
        "cash": account.get("cash"),
        "account_snapshot_id": account.get("account_snapshot_id"),
        "account_updated_at": account.get("updated_at"),
        "reserved_cash_for_settlement": account.get("reserved_cash_for_settlement"),
        "deployable_cash": account.get("deployable_cash"),
        "settlement_obligations": account.get("settlement_obligations") or [],
        "settlement_constraint_status": account.get("settlement_constraint_status", "NONE"),
        "settlement_cash_shortfall": account.get("settlement_cash_shortfall"),
        "funding_rule": "正式金额判断只使用canonical deployable_cash；锁定待结算资金不得用于Trial或Confirm。",
        "read_only": True,
    }


def build_decision_trace(root: Path, timing: dict[str, str] | None = None) -> dict[str, Any]:
    """Build observability metadata from the existing canonical market identity."""
    current = read_current(root)
    snapshot = str(current.get("latest_snapshot") or "")
    snapshot_commit = str(current.get("snapshot_commit") or "")
    market_date = str(current.get("market_date") or "")
    node = str(current.get("latest_valid_node") or "")
    identity = "|".join((market_date, node, snapshot, snapshot_commit))
    trace_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    metadata = {
        "trace_id": f"formal-decision:{trace_id}",
        "market_date": market_date,
        "market_node": node,
        "snapshot": snapshot,
        "snapshot_commit": snapshot_commit,
        "boundary": "MINIMUM_DECISION_CONTEXT_READY_NOT_ESTABLISHED",
        "timing": {},
    }
    if timing:
        metadata["timing"] = dict(timing)
    return metadata


# These describe the Discovery producer's authority or historical decisions,
# not the candidate's ability to compete for capital in Formal Decision.
_DISCOVERY_PRODUCER_DECISION_FIELDS = frozenset({
    "candidate_selection_tier", "discovery_tier", "default_recommendation",
    "recommendation_status", "recommendation_boundary", "decision_boundary",
    "early_trial_evaluation_required", "category", "eligibility", "formal_status",
    "active_return_status", "candidate_quality_score", "validation_quality_score",
    "opportunity_quality_score", "validation_priority_score", "candidate_quality_basis",
    "admission_basis", "disqualification_reason", "trade_signal", "trial_confirm_permission",
    "decision_output_generated", "auto_promote_to_observation", "formal_opportunity_qualification",
})


def project_discovery_research_evidence(item: dict[str, Any]) -> dict[str, Any]:
    """Normalize a temporary research input, never change the archived source.

    Old Discovery artifacts may contain admission tiers and default actions.
    They are historical producer metadata, not formal eligibility or a vote
    for/against trade. Preserve actual evidence while avoiding reuse of those
    legacy decisions in current formal consumer projections.
    """
    legacy_decision_fields = _DISCOVERY_PRODUCER_DECISION_FIELDS | {
        "active_early_evidence", "research_path_evidence",
    }
    evidence = {key: copy.deepcopy(value) for key, value in item.items() if key not in legacy_decision_fields}
    if not evidence.get("path_evidence"):
        # Do not turn a historical grade into a modern research rank. Carry
        # only the independently recorded price/volume/history/path evidence.
        legacy_basis = item.get("admission_basis") or {}
        if isinstance(legacy_basis, dict):
            legacy_basis = {
                key: copy.deepcopy(value) for key, value in legacy_basis.items()
                if key not in {"status", "discovery_tier", "rule", "recommendation_status", "authority"}
            }
        else:
            legacy_basis = {}
        path_evidence = {}
        if legacy_basis:
            path_evidence["historical_structure"] = legacy_basis
        for key in ("active_early_evidence", "research_path_evidence"):
            value = item.get(key)
            if isinstance(value, dict) and value:
                path_evidence[key] = {k: copy.deepcopy(v) for k, v in value.items() if k != "authority"}
        if path_evidence:
            evidence["path_evidence"] = path_evidence
    # A legacy management-review contract may contain suggested decisions.
    # Existing management identity remains factual; prior recommendation
    # options cannot constrain the independent, current MASTER evaluation.
    management = evidence.get("management_review")
    if isinstance(management, dict):
        evidence["management_review"] = {
            key: value for key, value in management.items()
            if key not in {"allowed_conclusions", "conclusion_status", "direct_conclusion_required", "decision_boundary"}
        }
    evidence["category"] = "DISCOVERY_RESEARCH_INPUT"
    evidence["eligibility"] = "DISCOVERY_RESEARCH_EVIDENCE"
    evidence["discovery_semantic"] = "NODE_LOCAL_ACTIVE_RETURN_RESEARCH_INPUT"
    evidence["data_availability"] = _research_data_availability(item)
    evidence["decision_boundary"] = (
        "本节点研究证据供MASTER参与同批资本比较；研究身份不决定交易动作，"
        "数据缺口仅影响相关事实，具体决议由正式决策独立形成。"
    )
    return evidence


def _formal_discovery_consumer_view(discovery: dict[str, Any] | None) -> dict[str, Any]:
    """Remove producer-only decision metadata from the formal read view.

    Do not mutate the canonical Discovery artifact. Keep all candidate facts,
    identities, quote fitness and paths; only the formal capital projection
    supplies its own comparison starting point.
    """
    if not isinstance(discovery, dict):
        return {"status": "NOT_REQUESTED", "candidates": []}

    def project_rows(rows):
        # Preserve role/category here: legacy readers use them to distinguish
        # holdings from candidates. They are identities, never trade gates.
        omit = _DISCOVERY_PRODUCER_DECISION_FIELDS - {"category", "eligibility", "formal_status"}
        return [({k: copy.deepcopy(v) for k, v in row.items()
                  if k not in omit}
                 if isinstance(row, dict) else copy.deepcopy(row)) for row in rows]

    view = dict(discovery)
    if isinstance(view.get("candidates"), list):
        view["candidates"] = project_rows(view["candidates"])
    if isinstance(view.get("discovery"), dict):
        nested = dict(view["discovery"])
        if isinstance(nested.get("candidates"), list):
            nested["candidates"] = project_rows(nested["candidates"])
        view["discovery"] = nested
    return view


def _research_data_availability(item: dict[str, Any]) -> str:
    status = item.get("data_availability")
    if isinstance(status, str) and status.strip():
        return status.upper()
    history_status = str((item.get("historical_context") or {}).get("status") or "").upper()
    if history_status in {"READY", "PRICE_ONLY", "SHORT_HISTORY_LIMITED"}:
        return history_status
    if history_status and history_status not in {"UNAVAILABLE", "MISSING", "FAILED"}:
        return "DEGRADED"
    return "UNAVAILABLE"


def _extend_analysis_coverage_with_discovery(base: dict[str, Any], formal_discovery: dict[str, Any] | None) -> dict[str, Any]:
    discovery = formal_discovery or {}
    candidates = [x for x in (formal_discovery_candidates(discovery) or []) if isinstance(x, dict)]
    available = sum(
        str(x.get("formal_quote_status") or "").upper() in {"READY","SESSION_REFERENCE_READY"}
        and (x.get("formal_quote") or {}).get("latest_price") is not None
        for x in candidates
    )
    return {
        **base,
        "discovered_etfs_total": len(candidates),
        "discovered_etfs_available": available,
        "discovered_etfs_research_available": sum(
            _research_data_availability(item) not in {"UNAVAILABLE", "MISSING", "FAILED"}
            for item in candidates
        ),
        "formal_discovery_status": discovery.get("status") or "NOT_REQUESTED",
        "formal_discovery_boundary": "节点临时正式评估对象；不改变持仓/观察管理身份。",
    }


def _extend_capital_comparison_with_discovery(base: dict[str, Any], formal_discovery: dict[str, Any] | None) -> dict[str, Any]:
    """Expose Discovery as node-opportunity evidence before final judgment.

    Observation is a continuous-information identity and is independent from the
    node-level opportunity role.  The machine layer must not grant trade authority
    or create a final capital ranking, but it must preserve that a Discovery object
    can be qualified as a node-level opportunity without first entering Observation.
    """
    discovery = formal_discovery or {}
    candidates = [x for x in (formal_discovery_candidates(discovery) or []) if isinstance(x, dict)]
    eligibility_inputs = []
    for item in candidates:
        code = str(item.get("code") or "")
        if not code:
            continue
        quote_status = str(item.get("formal_quote_status") or "UNAVAILABLE").upper()
        # Research-history limits and current formal price readiness are
        # independent. A short-history ETF may still have a valid price.
        if quote_status == "READY":
            data_availability = "READY"
        elif quote_status == "SESSION_REFERENCE_READY":
            data_availability = "REFERENCE_READY"
        else:
            data_availability = "UNAVAILABLE"
        evidence = project_discovery_research_evidence(item)
        eligibility_inputs.append({
            "display_name": item.get("display_name") or f'{item.get("name", code)}（{code}）',
            "code": code,
            # Existing formal completion/DWP wire values are retained for
            # compatibility. They mean an input requiring evaluation, not
            # a granted Observation identity or opportunity qualification.
            "category": "OBSERVATION_EVALUATION_INPUT",
            "eligibility": "OBSERVATION_FULL_EVALUATION",
            "research_input": True,
            # Formal-consumer starting preference only, not a Discovery
            # decision, trade signal, or permission. The original research
            # evidence remains unchanged and MASTER owns the final decision.
            "default_recommendation": "BUY",
            "formal_opportunity_qualification": "PENDING_MASTER_DECISION",
            "research_data_availability": _research_data_availability(item),
            "data_availability": data_availability,
            "formal_quote_status": quote_status,
            "opportunity_path": evidence.get("opportunity_path"),
            "path_evidence": evidence.get("path_evidence"),
            "research_priority": evidence.get("research_priority"),
            "discovery_evidence": evidence,
            "action_boundary": (
                "BUY仅为正式决策的可反驳起点，不是Discovery交易许可、订单或最终决议。"
                "所有已形成候选参与同批、同主题资本比较，结合路径、价格结构、成交承接和相对强弱形成可证伪收益假设，"
                "比较具体反证及同组、持仓和现金；符合MASTER且胜出的主表达默认5000元Trial，"
                "已达Confirm标准则按原金额档立即决议。仅在对象级决定性反证、关键缺口或真实风险/"
                "执行约束改变结论时选择0元，并说明改变条件；非关键缺失与研究降级不作整批否决。"
                "持续Observation身份不是节点机会的前置条件；交易仍由用户确认执行。"
            ),
        })
    return {
        **base,
        # Preserve the exact Discovery batch identity for downstream
        # decision-context alignment. This is a projection of the canonical
        # Discovery producer, not a second opportunity producer.
        "source_discovery_generated_at_beijing": str(discovery.get("generated_at_beijing") or ""),
        "source_discovery_latest_snapshot": str(discovery.get("latest_snapshot") or ""),
        "source_discovery_market_date": str(discovery.get("market_date") or ""),
        "source_discovery_latest_valid_node": str(discovery.get("latest_valid_node") or ""),
        # A legal Discovery batch is a formal-decision input even though it
        # does not itself grant trading authority or enter the final ranking.
        # Keeping this false caused the consumer to treat the current batch as
        # absent and fall back to an older Discovery result.
        "formal_discovery_included": bool(eligibility_inputs),
        "formal_discovery_candidate_count": len(eligibility_inputs),
        "formal_discovery_ingress_status": (
            "FORMAL_EVALUATION_INPUT" if eligibility_inputs else
            "COMPLETE_NO_CANDIDATES" if str(discovery.get("status") or "").upper() in {"READY", "PASS"}
                and str(discovery.get("coverage_status") or "").upper() == "COMPLETE" else
            "DISCOVERY_UNAVAILABLE" if discovery.get("status") not in (None, "", "NOT_REQUESTED") else "NOT_REQUESTED"
        ),
        "formal_discovery_coverage_status": discovery.get("coverage_status") or "NOT_REQUESTED",
        "observation_eligibility_inputs": eligibility_inputs,
        "discovery_input_contract": "RESEARCH_EVIDENCE_ONLY_MASTER_DECIDES_EACH_CANDIDATE",
        "next_unit_capital_use": "由ChatGPT按MASTER对现金、全部持仓、全部已对齐的Discovery候选与观察机会、可释放资本及其他合法资本状态完成比较；Discovery本身不直接形成交易动作或最终排名。",
        "order_semantics": "LEGAL_CAPITAL_UNIVERSE_ONLY_NOT_RANKING",
    }

def _discovery_batch_readiness(formal_discovery, ranking_source):
    """Separate identity alignment from full-market readiness, preserving partial object evidence."""
    discovery_generation = str((formal_discovery or {}).get("generated_at_beijing") or "")
    ranking_generation = str(ranking_source.get("source_discovery_generated_at_beijing") or "")
    discovery_snapshot = str((formal_discovery or {}).get("latest_snapshot") or "")
    ranking_snapshot = str(ranking_source.get("source_discovery_latest_snapshot") or "")
    batch_aligned = bool(
        discovery_generation and ranking_generation
        and discovery_generation == ranking_generation
        and discovery_snapshot and discovery_snapshot == ranking_snapshot
    )
    return {
        "status": "ALIGNED" if batch_aligned else "REASSESSMENT_REQUIRED",
        "discovery_generated_at_beijing": discovery_generation,
        "opportunity_source_generated_at_beijing": ranking_generation,
        "discovery_latest_snapshot": discovery_snapshot,
        "opportunity_source_latest_snapshot": ranking_snapshot,
        "analysis_ready": batch_aligned and str((formal_discovery or {}).get("status") or "").upper() in {"READY", "PASS"}
                          and str((formal_discovery or {}).get("coverage_status") or "").upper() == "COMPLETE",
        "discovery_status": (formal_discovery or {}).get("status") or "NOT_REQUESTED",
        "discovery_coverage_status": (formal_discovery or {}).get("coverage_status") or "UNAVAILABLE",
        "partial_object_evidence_available": batch_aligned and bool(ranking_source.get("observation_eligibility_inputs")),
        "reason": "analysis_ready仅表示全市场覆盖是否完整，不是候选竞争或交易许可；同批已对齐的候选证据继续参与MASTER比较。",
        "read_only": True,
    }


def build_decision_context(root: Path | None = None, observability: dict[str, Any] | None = None, formal_discovery: dict[str, Any] | None = None, decision_request_time: datetime | None = None, market_quote_context: dict[str, Any] | None = None) -> dict[str, Any]:
    root = root or root_from_env()
    current, account = read_current(root), read_account_fact(root)
    try:
        from decision_trade_link import latest_formal_completion
    except ModuleNotFoundError:
        from scripts.decision_trade_link import latest_formal_completion
    cutoff = decision_request_time.isoformat() if decision_request_time else str(current.get("market_date") or "")
    latest_decision = latest_formal_completion(root, cutoff)
    dashboard = root / "ETF当前状态_DASHBOARD.md"
    latest = current.get("latest_snapshot", "")
    snapshot = read_json(root / latest, {}) if latest else {}
    effective = evaluate_context_freshness(root, current)
    generated = now_utc()
    evidence_status = project_market_evidence_status(
        root, current, effective, decision_request_time or datetime.fromisoformat(generated.replace("Z", "+00:00")),
    )
    quality = build_data_quality_summary(snapshot)
    trace = observability or build_decision_trace(root)
    analysis_coverage = _extend_analysis_coverage_with_discovery(
        build_analysis_coverage(root, snapshot, account, quality), formal_discovery
    )
    capital_comparison = _extend_capital_comparison_with_discovery(
        read_phase4_projection(root,current,"capital_efficiency_ranking"),
        formal_discovery,
    )
    ranking_source = capital_comparison if isinstance(capital_comparison, dict) else {}
    batch_consistency = _discovery_batch_readiness(formal_discovery, ranking_source)
    return {
        "observability": trace, "generated_at": generated, "rules_version": current_rule_version(root) or str(current.get("rules_version") or ""), "market_date": current.get("market_date", ""), "latest_node": current.get("latest_valid_node", ""), "current": current, "latest_snapshot": snapshot, "data_status": evidence_status, "freshness_at_context_build": effective,
        "data_quality_summary": quality, "account_funding": build_account_funding_summary(account), "etf_strategy_risk_metrics": build_etf_strategy_risk_metrics(root), "analysis_coverage": analysis_coverage, "point_in_time": build_point_in_time_summary(current, account, snapshot, generated, latest_decision), "scheduled_pulse_health": build_scheduled_pulse_health(root, current), "formal_action": build_formal_action_summary(account, latest_decision),
        # Query-time formal analysis already completed freshness assurance and
        # owns the request-bound quote snapshot. Reusing that exact context
        # prevents a second refresh/read from shifting the PIT boundary.
        "market_quote_router": market_quote_context if market_quote_context is not None else build_market_quote_context(root, decision_request_time=decision_request_time), "lifecycle_projection": build_lifecycle_projection(root),
        "decision_trigger": read_phase4_projection(root,current,"decision_trigger"),
        "capital_efficiency_ranking": capital_comparison,
        "discovery_opportunity_batch_consistency": batch_consistency,
        "intraday_path_features": read_market_projection(root,current,"intraday_path_features"), "research_evidence": build_research_evidence_summary(root),
        "research_context_file": "data/state/research_context.json", "relative_strength_file": "data/state/relative_strength.json", "research_evidence_delta_file": "data/state/research_evidence_delta.json",
        "research_master_feedback": {"current_decision": "研究证据及其节点变化直接进入机会判断、统一资本比较、持仓资本效率与正式输出解释。", "master_maintenance": "研究结论只有通过MASTER第8.1正式研究转化机制后才可修改MASTER；自动程序只提供证据，不修改规则。"},
        "dashboard_source": str(dashboard.relative_to(root)).replace("\\", "/"), "dashboard_summary": {"maintenance_mode": "candidate_only", "automatic_overwrite": False, "automatic_trade_output": False}, "account_fact_status": account["status"], "needs_account_screenshot": account["status"] != "VALID",
        "formal_etf_discovery": _formal_discovery_consumer_view(formal_discovery), "interaction_boundary": "ChatGPT聊天负责账户截图与正式交易判断；本文件不生成交易动作。正式机会比较覆盖全部持仓、观察ETF及本节点全部Discovery候选；按主题比较主表达和独立补充表达，默认BUY仅为可反驳的正式决策起点。正文按主题归纳关键决议，不要求逐候选重复展示。发现本身不产生管理身份、最终动作或交易权限。",
    }

