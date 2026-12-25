from __future__ import annotations

import json
import hashlib
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
try:
    from lifecycle_state import build_lifecycle_projection
except ModuleNotFoundError:
    from scripts.lifecycle_state import build_lifecycle_projection
try:
    from process_state_sync_request import is_broker_screenshot_request
except ModuleNotFoundError:
    from scripts.process_state_sync_request import is_broker_screenshot_request
try:
    from formal_request_consumer import classify_formal_request_consumer_state
except ModuleNotFoundError:
    from scripts.formal_request_consumer import classify_formal_request_consumer_state

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "data" / "state"
TZ = timezone(timedelta(hours=8))

FILES = {
    "current": STATE / "CURRENT.json",
    "account": STATE / "account_fact.json",
    "equity": STATE / "etf_strategy_equity.json",
    "risk_evidence": STATE / "skfolio_risk_evidence.json",
    "query": STATE / "query_context.json",
    "decision": STATE / "decision_context.json",
    "maintenance": STATE / "maintenance_health.json",
}
OUT = STATE / "e2e_status.json"
POST_MARKET_REVIEW = ROOT / "post_market_review" / "post_market_review_event.json"
REVIEW_DIR = ROOT / "events" / "reviews"
FORMAL_REQUEST_SOURCES = {
    "CHATGPT_MANUAL_FORMAL_ANALYSIS",
    "CHATGPT_MANUAL_SCHEDULED_FORMAL_ANALYSIS",
    "CHATGPT_SCHEDULED_FORMAL_ANALYSIS",
}

def _review_due_time(policy: dict) -> str | None:
    value = ((policy.get("scheduled_trade_review") or {}).get("due_time") if isinstance(policy, dict) else None)
    value = str(value or "").strip()
    return value if len(value) == 5 and value[2] == ":" else None

def _review_due_state(review_date: str, current_date: str, now: datetime, due_time: str) -> str:
    if review_date < current_date:
        return "PRIOR_DAY_OVERDUE"
    if review_date > current_date:
        return "NOT_DUE_TODAY"
    due = datetime.strptime(f"{review_date} {due_time}", "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
    return "DUE_OR_OVERDUE" if now >= due else "NOT_DUE_TODAY"


def formal_parent_request(request_id: str) -> dict:
    """Return the exact durable parent only when it is a Formal Decision ingress."""
    request_id = str(request_id or "").strip()
    if not request_id or any(part in request_id for part in ("/", "\\\\", "..")):
        return {}
    request = read_json(ROOT / "requests" / "live_snapshot" / f"{request_id}.json")
    if str(request.get("request_id") or "").strip() != request_id:
        return {}
    if str(request.get("request_type") or "").upper() != "MARKET_QUOTE_REFRESH":
        return {}
    if str(request.get("source") or "").upper() not in FORMAL_REQUEST_SOURCES:
        return {}
    intent = request.get("intent")
    query_intent = intent.get("query_intent") if isinstance(intent, dict) else intent or request.get("query_intent")
    if str(query_intent or "").upper() != "FORMAL_INTRADAY_ANALYSIS":
        return {}
    return request


def context_read_contract(path: Path, parsed: dict) -> dict:
    """Expose trustworthy read evidence for large request-bound JSON files."""
    try:
        raw = path.read_bytes()
    except OSError:
        return {"status": "UNVERIFIED_READ", "path": str(path), "byte_count": None, "sha256": None}
    try:
        display_path = str(path.relative_to(ROOT))
    except ValueError:
        display_path = str(path)
    return {
        "status": "READ_OK" if raw.strip() else "VERIFIED_EMPTY",
        "path": display_path,
        "byte_count": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "parsed_object": isinstance(parsed, dict) and bool(parsed),
    }


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def read_json_with_bounded_retry(path: Path, attempts: int = 3, delay_seconds: float = 0.2) -> tuple[dict, int]:
    """Re-read the same canonical file after an empty/transient read.
    
    This is a read-recovery guard only: it never substitutes an older file or
    creates a second request. The returned attempt count is persisted for audit.
    """
    last = {}
    for attempt in range(1, max(1, attempts) + 1):
        last = read_json(path)
        if last:
            return last, attempt
        if attempt < attempts:
            time.sleep(delay_seconds)
    return last, max(1, attempts)


def parse_time(value: object) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def formal_gate_recovery_timeout(gate: dict, now: datetime, query: dict) -> bool:
    """Return True only for an orphaned Formal gate past the producer bound.

    A missing request-bound context normally means WAIT.  It becomes a
    terminal recovery boundary only when the durable parent timestamp is past
    the existing workflow timeout and the canonical query context is still
    empty/unbound.  This prevents an old gate from blocking every later
    Formal request while preserving the normal same-request wait contract.
    """
    if not isinstance(gate, dict) or not isinstance(query, dict):
        return False
    pack = query.get("decision_fact_pack")
    trigger = pack.get("trigger") if isinstance(pack, dict) else None
    bound_id = str((trigger or {}).get("request_id") or "").strip() if isinstance(trigger, dict) else ""
    if bound_id:
        return False
    requested = parse_time(gate.get("requested_at_beijing"))
    if requested is None:
        return False
    policy = read_json(ROOT / "config" / "runtime_policy.json")
    timeout_minutes = int(policy.get("workflow_timeout_minutes") or 6)
    return (now - requested).total_seconds() >= timeout_minutes * 60


def write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def market_component(current: dict) -> dict:
    freshness = current.get("data_freshness") or {}
    node = str(current.get("node_status") or "UNKNOWN").upper()
    fresh = str(freshness.get("status") or "UNKNOWN").upper()
    if node == "READY" and fresh == "PASS":
        status = "READY"
        reason = "latest market snapshot is valid"
    elif current.get("latest_snapshot") and fresh in {"DEGRADED", "PASS"}:
        status = "DEGRADED"
        reason = f"market data quality={fresh}, node={node}"
    else:
        status = "BLOCKED"
        reason = "no usable latest market snapshot"
    return {
        "status": status,
        "reason": reason,
        "snapshot": current.get("latest_snapshot"),
        "captured_at": current.get("captured_at"),
        "market_phase": freshness.get("market_phase"),
    }


def latest_broker_screenshot_request() -> tuple[Path | None, dict]:
    directory = ROOT / "requests" / "live_snapshot"
    candidates = []
    for path in directory.glob("*.json"):
        request = read_json(path)
        if not is_broker_screenshot_request(request):
            continue
        stamp = parse_time(request.get("request_time_beijing") or request.get("requested_at_beijing") or request.get("request_time"))
        if stamp:
            candidates.append((stamp, path, request))
    if not candidates:
        return None, {}
    _, path, request = max(candidates, key=lambda item: item[0])
    return path, request



def _same_fact_value(left: object, right: object) -> bool:
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return float(left) == float(right)
    return left == right


def _request_account_fact_consumed(request: dict, canonical: dict) -> bool:
    """Prove request consumption from effective time or exact screenshot provenance."""
    supplied = request.get("account_fact") if isinstance(request, dict) else None
    if not isinstance(supplied, dict):
        return False

    same_effective_time = supplied.get("updated_at") == canonical.get("updated_at")
    captured_at = parse_time(request.get("screenshot_captured_at_beijing"))
    canonical_updated_at = parse_time(canonical.get("updated_at"))
    same_screenshot_provenance = bool(
        captured_at
        and canonical_updated_at
        and captured_at == canonical_updated_at
        and supplied.get("source")
        and supplied.get("source") == canonical.get("source")
    )
    # A request can be a duplicate envelope for the exact screenshot already
    # consumed. In that case its market-time field may differ from the account
    # capture/effective time; only the explicit capture timestamp + source
    # provenance can establish equivalence. Request creation time is never used.
    if not (same_effective_time or same_screenshot_provenance):
        return False
    if same_screenshot_provenance and supplied.get("source") != canonical.get("source"):
        return False

    scalar_keys = (
        "status", "last_confirmed_market_date", "total_asset", "stock_market_value",
        "cash", "holding_pnl", "daily_pnl", "daily_pnl_pct", "validity_mode",
        "reserved_cash_for_settlement", "settlement_constraint_status",
    )
    for key in scalar_keys:
        if key in supplied and not _same_fact_value(supplied.get(key), canonical.get(key)):
            return False
    supplied_positions = supplied.get("positions")
    canonical_positions = canonical.get("positions")
    if (
        not isinstance(supplied_positions, list)
        or not isinstance(canonical_positions, list)
        or len(supplied_positions) != len(canonical_positions)
    ):
        return False
    canonical_by_code = {
        str(position.get("code") or ""): position
        for position in canonical_positions
        if isinstance(position, dict)
    }
    position_aliases = {"cost": "cost_price", "last_price": "current_price"}
    seen_codes = set()
    for position in supplied_positions:
        if not isinstance(position, dict):
            return False
        code = str(position.get("code") or "")
        current = canonical_by_code.get(code)
        if not code or code in seen_codes or current is None:
            return False
        seen_codes.add(code)
        for key, value in position.items():
            if key == "asset_type" and value == "CONVERTIBLE_BOND":
                if (
                    current.get("asset_type") != "OTHER"
                    or current.get("security_type") != "CONVERTIBLE_BOND"
                ):
                    return False
                continue
            # Canonical account facts use cost/last_price; accept legacy
            # cost_price/current_price aliases only when the canonical position
            # actually exposes those fields.
            canonical_key = key if key in current else position_aliases.get(key, key)
            if canonical_key not in current or not _same_fact_value(value, current.get(canonical_key)):
                return False
    return True


def account_component(account: dict, current: dict) -> dict:
    status_raw = str(account.get("status") or "UNKNOWN").upper()
    account_time = parse_time(account.get("updated_at"))
    broker_path, broker_request = latest_broker_screenshot_request()
    request_time = parse_time(broker_request.get("request_time_beijing") or broker_request.get("requested_at_beijing") or broker_request.get("request_time"))
    broker_request_consumed = _request_account_fact_consumed(broker_request, account)
    ingress_pending = bool(broker_path and request_time and not broker_request_consumed and (account_time is None or request_time > account_time))
    audit_events = account.get("account_change_events_after_confirmed_at") or []
    pending_events = []
    for event in audit_events:
        event_time = parse_time(event.get("event_time")) if isinstance(event, dict) else None
        if account_time is not None and event_time is not None and event_time <= account_time:
            continue
        if isinstance(event, dict) and str(event.get("reconciliation_status") or "").upper().startswith("RECONCILED"):
            continue
        pending_events.append(event)

    needs_update = bool(current.get("needs_account_update")) or bool(pending_events)
    settlement_status = str(account.get("settlement_constraint_status") or "NONE").upper()
    settlement_blocked = settlement_status in {"INSUFFICIENT_CASH", "DEADLINE_PASSED_UNCONFIRMED", "UNCONFIRMED_DEADLINE_PASSED"}
    if ingress_pending:
        status = "BLOCKED"
        reason = "ACCOUNT_SYNC_NOT_PERFORMED: latest broker screenshot request has not converged into canonical account_fact"
        return {
            "status": status,
            "reason": reason,
            "updated_at": account.get("updated_at"),
            "source": account.get("source"),
            "pending_change_events": pending_events,
            "historical_audit_event_count": len(audit_events),
            "pending_broker_request": {
                "path": str(broker_path.relative_to(ROOT)).replace("\\", "/"),
                "request_id": broker_request.get("request_id"),
                "request_time": request_time.isoformat(timespec="seconds"),
                "has_account_fact": isinstance(broker_request.get("account_fact"), dict),
                "status": "ACCOUNT_SYNC_NOT_PERFORMED",
            },
        }
    if status_raw == "VALID" and settlement_blocked:
        status = "DEGRADED"
        reason = f"SETTLEMENT_CONSTRAINT:{settlement_status}; deployable cash must be used for funding decisions"
    elif status_raw == "VALID" and not needs_update:
        status = "READY"
        reason = "confirmed account facts remain valid; historical audit deltas are not pending updates"
    elif status_raw == "VALID":
        status = "DEGRADED"
        reason = "account change event exists after the latest confirmed account fact"
    else:
        status = "BLOCKED"
        reason = "confirmed account facts unavailable"
    return {
        "status": status,
        "reason": reason,
        "updated_at": account.get("updated_at"),
        "source": account.get("source"),
        "pending_change_events": pending_events,
        "historical_audit_event_count": len(audit_events),
        "cash": account.get("cash"),
        "reserved_cash_for_settlement": account.get("reserved_cash_for_settlement", 0),
        "deployable_cash": account.get("deployable_cash"),
        "settlement_constraint_status": settlement_status,
    }


def latest_formal_review_risk() -> dict:
    directory = ROOT / "events" / "reviews"
    candidates = []
    if directory.exists():
        for path in directory.glob("*.json"):
            event = read_json(path)
            review = event.get("review") or event.get("formal_review") or {}
            fact = review.get("etf_strategy_known_net") or {}
            try:
                risk = float(fact.get("etf_strategy_risk_rate_pct"))
                equity = float(fact.get("known_net_strategy_equity"))
            except (TypeError, ValueError):
                continue
            updated = parse_time(event.get("updated_at_beijing") or event.get("account_updated_at"))
            if updated is None:
                continue
            candidates.append((updated, {"risk_pct": risk, "equity": equity, "updated_at": updated.isoformat(timespec="seconds"), "market_date": event.get("market_date") or review.get("market_date"), "source": str(path.relative_to(ROOT)).replace("\\", "/")}))
    return max(candidates, key=lambda x: x[0])[1] if candidates else {}


def risk_component(equity: dict, current: dict, risk_evidence: dict | None = None) -> dict:
    risk_evidence = risk_evidence or {}
    evidence_status = str(risk_evidence.get("status") or "").upper()
    evidence_alignment = str(risk_evidence.get("data_alignment") or "").upper()
    summary = equity.get("summary") or {}
    # Auxiliary risk-side research may lag today's market date without
    # invalidating the Gross strategy risk fact.
    risk_fact_date = str(
        current.get("last_confirmed_market_date")
        or current.get("market_date")
        or ""
    )
    reconstruction_pct = summary.get("current_strategy_return_pct_gross", summary.get("known_net_current_strategy_return_pct"))
    reconstruction_generated = equity.get("generated_at")
    reconstruction_as_of = str(equity.get("as_of_transaction_date") or summary.get("as_of_transaction_date") or equity.get("replay_cutoff") or "")
    market_date = str(current.get("market_date") or "")
    reconstruction_fresh_for_market = bool(
        reconstruction_as_of and risk_fact_date and reconstruction_as_of >= risk_fact_date
    )

    formal_review = latest_formal_review_risk()
    formal_review_pct = formal_review.get("risk_pct")
    if "current_strategy_return_pct_gross" not in summary and formal_review_pct is not None:
        # Historical Known-net evidence cannot upgrade a stale or missing
        # current Gross reconstruction. It remains audit context only.
        return {
            "status": "DEGRADED",
            "fact_status": "UNAVAILABLE",
            "reason": "current Gross reconstruction is unavailable; historical formal risk evidence is audit-only",
            "etf_strategy_risk_pct": None,
            "source": "data/state/etf_strategy_equity.json",
            "historical_risk_pct": round(float(formal_review_pct), 2),
            "historical_risk_source": formal_review.get("source"),
            "historical_risk_updated_at": formal_review.get("updated_at"),
            "formal_review_market_date": formal_review.get("market_date"),
            "reconstruction_risk_pct": reconstruction_pct,
            "reconstruction_generated_at": reconstruction_generated,
            "reconstruction_as_of_transaction_date": reconstruction_as_of,
            "reconstruction_fresh_for_market_date": reconstruction_fresh_for_market,
            "data_quality": "HISTORICAL_KNOWN_NET_COMPATIBILITY_ONLY",
        }
    if reconstruction_pct is not None and reconstruction_fresh_for_market:
        return {
            "status": "READY",
            "reason": "formal ETF strategy risk metric is available from a fresh canonical reconstruction",
            "etf_strategy_risk_pct": reconstruction_pct,
            "source": "data/state/etf_strategy_equity.json",
            "source_updated_at": reconstruction_generated,
            "reconstruction_as_of_transaction_date": reconstruction_as_of,
            "reconstruction_fresh_for_market_date": True,
            "data_quality": summary.get("known_net_equity_data_quality"),
        }
    if reconstruction_pct is not None:
        return {
            "status": "DEGRADED",
            "fact_status": "STALE",
            "reason": "ETF strategy equity reconstruction is stale for the current market date and Dashboard cannot be used as a fallback",
            "etf_strategy_risk_pct": None,
            "source": "data/state/etf_strategy_equity.json",
            "stale_reconstruction_risk_pct": reconstruction_pct,
            "source_updated_at": reconstruction_generated,
            "reconstruction_as_of_transaction_date": reconstruction_as_of,
            "reconstruction_fresh_for_market_date": False,
            "data_quality": summary.get("known_net_equity_data_quality"),
        }
    return {
        "status": "BLOCKED",
        "fact_status": "UNAVAILABLE",
        "reason": "formal ETF strategy risk metric is unavailable and Dashboard is projection-only",
        "etf_strategy_risk_pct": None,
        "source": "",
        "data_quality": summary.get("known_net_equity_data_quality"),
    }

def context_component(query: dict, decision: dict) -> dict:
    """Expose current-product usability while preserving diagnostic observability."""
    query_ok = bool(query)
    decision_ok = bool(decision)
    direct_current_main = bool(
        query_ok
        and decision_ok
        and isinstance(query.get("formal_reply_freeze"), dict)
        and str(query.get("formal_reply_freeze", {}).get("status") or "").upper() == "NOT_APPLICABLE"
        and isinstance(query.get("formal_etf_discovery"), dict)
        and str(query.get("formal_etf_discovery", {}).get("status") or "").upper() in {"READY", "DEGRADED", "NOT_REQUESTED"}
        and str(query.get("market_date") or "").strip()
    )
    # A non-empty decision context or projected gate cannot substitute for
    # the canonical request-bound query context. Fail closed if the handoff
    # is empty or lacks a consumable fact pack.
    query_pack = query.get("decision_fact_pack") if isinstance(query, dict) else None
    query_trigger = query_pack.get("trigger") if isinstance(query_pack, dict) else None
    query_has_request_facts = bool(
        isinstance(query_pack, dict)
        and isinstance(query_trigger, dict)
        and str(query_trigger.get("request_id") or "").strip()
        and isinstance(query_pack.get("decision_work_package"), dict)
        and bool(query_pack.get("decision_work_package", {}).get("problem_graph"))
    )
    if query_ok and not query_has_request_facts:
        if direct_current_main:
            return {
                "status": "READY",
                "reason": "current-main fixed facts are directly consumable; no request-bound Formal Decision context is applicable",
                "query_context": True,
                "decision_context": decision_ok,
                "request_bound": False,
                "formal_reply_gate": None,
                "direct_current_main": True,
            }
        query_ok = False
    if not query_ok:
        return {
            "status": "BLOCKED",
            "reason": "canonical request-bound query context is empty, invalid, or missing a consumable fact pack",
            "query_context": False,
            "decision_context": decision_ok,
            "formal_reply_gate": None,
        }
    if not query_ok and not decision_ok:
        return {
            "status": "BLOCKED",
            "reason": "query and decision contexts are unavailable",
            "query_context": False,
            "decision_context": False,
        }
    if not query_ok or not decision_ok:
        return {
            "status": "DEGRADED",
            "reason": "one derived decision context is missing",
            "query_context": query_ok,
            "decision_context": decision_ok,
        }

    observability = decision.get("observability") or {}
    boundary = str(observability.get("boundary") or "").strip()
    completeness = decision.get("formal_intraday_context_completeness") or {}
    completeness_status = str(completeness.get("status") or "").strip().upper()

    if completeness_status == "DECISION_CONTEXT_INCOMPLETE":
        return {
            "status": "DEGRADED",
            "reason": "formal decision context is incomplete",
            "query_context": True,
            "decision_context": True,
            "minimum_decision_context": "INCOMPLETE",
            "observability_boundary": boundary or None,
        }

    decision_fact_pack = query.get("decision_fact_pack") or {}
    trigger = decision_fact_pack.get("trigger") or {}
    request_id = str(trigger.get("request_id") or "").strip()
    requested_at_beijing = str(trigger.get("requested_at_beijing") or "").strip()
    parent_request = formal_parent_request(request_id)
    request_bound = bool(request_id and requested_at_beijing and parent_request)
    decision_work_package = decision_fact_pack.get("decision_work_package")
    consumer_manifest = {
        "request_id": request_id,
        "requested_at_beijing": requested_at_beijing,
        "query_context_path": "data/state/query_context.json",
        "decision_context_path": "data/state/decision_context.json",
        "decision_work_package_present": isinstance(decision_work_package, dict),
        "required_fields": [
            "decision_fact_pack.trigger.request_id",
            "decision_fact_pack.formal_reply_freeze",
            "decision_fact_pack.decision_work_package.problem_graph",
        ],
        "read_strategy": "GATE_FIRST_CONTENTS_METADATA_THEN_GIT_BLOBS_BASE64",
        "large_payload_empty_read": "REVERIFY_SAME_GITHUB_SOURCE_BEFORE_MISSING",
        "large_payload_read_contract": "USE_GITHUB_API_CONTENTS_OR_BLOB_FOR_FILES_OVER_1MB",
        "large_payload_source_url": "https://api.github.com/repos/{owner}/{repo}/contents/data/state/query_context.json?ref=main",
        "large_payload_blob_source_url": "https://api.github.com/repos/{owner}/{repo}/git/blobs/{blob_sha}",
        "large_payload_read_order": [
            "contents_metadata_only",
            "resolve_blob_sha_from_contents_metadata",
            "git_blobs_get_base64_content",
            "decode_and_validate_same_blob_sha256",
        ],
    }
    reply_freeze = decision_fact_pack.get("formal_reply_freeze") or {}
    # READY is consumable only when the same request carries a real DWP.
    # Prevent a stale gate from surviving an empty or replaced query_context.
    dwp_problem_graph_ready = (
        isinstance(decision_work_package, dict)
        and bool(decision_work_package.get("problem_graph"))
    )
    gate_blockers = list(reply_freeze.get("blockers") or [])
    if request_bound and not dwp_problem_graph_ready:
        gate_blockers.append("DECISION_WORK_PACKAGE_NOT_CONSUMABLE")
    formal_reply_gate = {
        "request_id": request_id,
        "requested_at_beijing": requested_at_beijing,
        "status": (
            str(reply_freeze.get("status") or "UNKNOWN").strip().upper()
            if dwp_problem_graph_ready else "IN_FLIGHT"
        ),
        "reply_freezable": bool(reply_freeze.get("reply_freezable")) and dwp_problem_graph_ready,
        "blockers": gate_blockers,
        "source": "decision_fact_pack.formal_reply_freeze",
        "consumer_manifest": consumer_manifest,
        # The gate is the existing small consumer surface.  Project the
        # request-bound facts needed for the first business decision here so
        # external consumers never need to transport the multi-megabyte
        # query_context payload merely to validate identity and DWP shape.
        "request_bound_fact_projection": {
            "trigger": {
                "request_id": request_id,
                "requested_at_beijing": requested_at_beijing,
            },
            "formal_reply_freeze": reply_freeze,
            "decision_work_package": decision_work_package,
            "source_path": "data/state/query_context.json",
            "source_is_canonical": True,
        },
        "projection_scope": "FORMAL_DECISION_REQUEST",
        "parent_request_source": parent_request.get("source"),
        "parent_request_entry_mode": parent_request.get("entry_mode"),
    } if request_bound else None
    # Account facts belong to portfolio mapping and execution confirmation.
    # Preserve the dependency status for downstream reconciliation, but do not
    # turn a missing or stale account fact into a market-level Formal Decision
    # reply blocker.
    account_gate = account_component(read_json(FILES["account"]), read_json(FILES["current"]))
    if request_bound and formal_reply_gate and account_gate.get("status") == "BLOCKED":
        formal_reply_gate = {
            **formal_reply_gate,
            "account_dependency": {
                "status": account_gate.get("status"),
                "reason": account_gate.get("reason"),
                "pending_broker_request": account_gate.get("pending_broker_request"),
            },
        }
    elif request_bound and formal_reply_gate:
        # A prior projection may have preserved ACCOUNT_SYNC_NOT_PERFORMED
        # after the canonical account fact converged. Remove only this stale
        # account-owned blocker; preserve unrelated formal blockers.
        stale_marker = "ACCOUNT_SYNC_NOT_PERFORMED: latest broker screenshot request has not converged into canonical account_fact"
        blockers = [item for item in (formal_reply_gate.get("blockers") or []) if item != stale_marker]
        if len(blockers) != len(formal_reply_gate.get("blockers") or []):
            formal_reply_gate = {
                **formal_reply_gate,
                "status": "READY" if not blockers else formal_reply_gate.get("status"),
                "reply_freezable": True if not blockers else formal_reply_gate.get("reply_freezable"),
                "blockers": blockers,
                "account_dependency": {
                    "status": account_gate.get("status"),
                    "reason": account_gate.get("reason"),
                    "pending_broker_request": account_gate.get("pending_broker_request"),
                },
            }
    if request_bound and formal_reply_gate:
        # Project the sole Formal Decision consumer contract into the existing
        # compact E2E gate.  This gives external Actors one machine-readable
        # handoff instead of requiring them to reinterpret reply_freezable.
        # Reuse the classifier; do not create a second readiness algorithm.
        consumer_query = {
            **query,
            "decision_fact_pack": {
                **decision_fact_pack,
                "formal_reply_freeze": {
                    **reply_freeze,
                    "status": formal_reply_gate["status"],
                    "reply_freezable": formal_reply_gate["reply_freezable"],
                    "request_id": request_id,
                    "blockers": formal_reply_gate["blockers"],
                },
            },
        }
        consumer_state = classify_formal_request_consumer_state(
            request_id,
            consumer_query,
        )
        formal_reply_gate = {
            **formal_reply_gate,
            "actor_action": consumer_state["actor_action"],
            "user_output_allowed": consumer_state["user_output_allowed"],
            "business_decision_allowed": consumer_state.get("business_decision_allowed", False),
            "final_content_generation_allowed": consumer_state.get("final_content_generation_allowed", False),
            "consumer_status": consumer_state["status"],
            "required_problem_ids": list(consumer_state.get("required_problem_ids") or []),
            "required_problem_count": int(consumer_state.get("required_problem_count") or 0),
            "business_answer_contract": consumer_state.get("business_answer_contract"),
            "ready_handoff": consumer_state.get("ready_handoff"),
        }
    fast_path = query.get("fast_path_latency") or {}
    latency_status = str(fast_path.get("latency_status") or "").strip().upper()
    observation_role = str(fast_path.get("latency_observation_role") or "").strip().upper()
    may_measure_original_decision_latency = fast_path.get("may_measure_original_decision_latency")
    # Older Formal Decision packets predate the explicit role flag. Preserve
    # their fail-closed latency contract, but never let a downstream
    # STATE_SYNC_ONLY/completion packet masquerade as original decision
    # latency merely because it is the newest request-bound query context.
    downstream_not_decision_latency = (
        observation_role == "DOWNSTREAM_COMPLETION_NOT_DECISION_REQUEST"
        or may_measure_original_decision_latency is False
        or latency_status == "DOWNSTREAM_NOT_DECISION_LATENCY"
    )
    original_decision_latency_scope = request_bound and not downstream_not_decision_latency

    if original_decision_latency_scope and latency_status != "OBSERVED":
        return {
            "status": "DEGRADED",
            "reason": "request-bound core-result latency contract is not fully observed",
            "query_context": True,
            "decision_context": True,
            "minimum_decision_context": "INCOMPLETE",
            "observability_boundary": boundary or None,
            "request_bound": True,
            "latency_status": latency_status or "MISSING",
            "latency_observation_role": observation_role or "FORMAL_DECISION_REQUEST",
            "formal_reply_gate": formal_reply_gate,
        }

    if boundary == "MINIMUM_DECISION_CONTEXT_READY_NOT_ESTABLISHED":
        # state_manager.build_decision_trace() emits this legacy marker by
        # default. It is observability metadata, not a readiness contract.
        # Request-scoped readiness is owned by the decision_fact_pack gates
        # above (identity/time + observed core-result latency) and by the
        # explicit formal context completeness contract. Treating the marker
        # itself as a request-bound blocker can re-block an already legal
        # business decision and delay the first user-visible reply.
        return {
            "status": "READY",
            "reason": "query and decision contexts are available; legacy minimum-ready observability is diagnostic only",
            "query_context": True,
            "decision_context": True,
            "minimum_decision_context": "READY_OR_NOT_APPLICABLE",
            "observability_boundary": boundary,
            "request_bound": request_bound,
            "formal_reply_gate": formal_reply_gate,
        }

    return {
        "status": "READY",
        "reason": "query and decision contexts are available with no active incompleteness",
        "query_context": True,
        "decision_context": True,
        "minimum_decision_context": "READY_OR_NOT_APPLICABLE",
        "observability_boundary": boundary or None,
        "request_bound": request_bound,
        "formal_reply_gate": formal_reply_gate,
    }


def lifecycle_component(current: dict) -> dict:
    projection = build_lifecycle_projection(ROOT)
    if projection.get("status") != "READY":
        return {"status": "BLOCKED", "reason": "lifecycle projection unavailable"}
    due = projection.get("decision_due_count", 0)
    return {
        "status": "READY",
        "reason": f"canonical lifecycle projection available; mandatory_due={due}",
        "as_of_market_date": projection.get("as_of_market_date", ""),
        "valid_trial_count": projection.get("valid_trial_count", 0),
        "active_confirm_count": projection.get("active_confirm_count", 0),
        "active_trial_count": projection.get("active_trial_count", 0),
        "decision_due_count": due,
        "overdue_count": projection.get("overdue_count", 0),
        "next_mandatory_node": projection.get("next_mandatory_node", ""),
        "source": "formal decision + executed trade facts",
    }


def _valid_close_review_completion(current: dict) -> dict:
    reference = current.get("close_review_closure") if isinstance(current, dict) else {}
    if not isinstance(reference, dict):
        return {}
    market_date = str(reference.get("market_date") or "")
    current_market_date = str((current or {}).get("market_date") or "")
    # A derived close-review closure may never advance beyond the canonical
    # CURRENT fact. Future-dated projections must not mask a stale/current
    # market fact or downgrade the system based on an unaccepted date.
    if current_market_date and market_date and market_date > current_market_date:
        return {}
    if not market_date or str(reference.get("status") or "").upper() != "CLOSED":
        return {}
    expected_review_path = f"events/reviews/{market_date}.json"
    formal_review_path = str(reference.get("formal_review_path") or "")
    if formal_review_path != expected_review_path:
        return {}

    review = read_json(REVIEW_DIR / f"{market_date}.json")
    closure = read_json(STATE / f"close_review_closure_{market_date}.json")
    if review.get("event_type") != "FORMAL_POST_CLOSE_REVIEW":
        return {}
    if str(review.get("market_date") or market_date) != market_date:
        return {}
    if not isinstance(review.get("review"), dict):
        return {}
    if str(closure.get("status") or "").upper() != "CLOSED":
        return {}
    review_status = review.get("review") or {}
    evidence_status = str(closure.get("review_evidence_status") or review_status.get("review_evidence_status") or "").upper()
    business_status = str(closure.get("business_completion_status") or review_status.get("business_completion_status") or "").upper()
    # Legacy fixtures may omit these diagnostic fields; only an explicit
    # degraded/failed marker invalidates the current completion projection.
    if evidence_status in {"DEGRADED", "FAIL", "FAILED", "INSUFFICIENT"}:
        return {}
    if business_status in {"DEGRADED", "FAIL", "FAILED", "INCOMPLETE", "INSUFFICIENT"}:
        return {}
    if str(closure.get("market_date") or market_date) != market_date:
        return {}
    if str(closure.get("formal_review_path") or "") != expected_review_path:
        return {}
    return {
        "market_date": market_date,
        "formal_review_path": expected_review_path,
        "closure_path": f"data/state/close_review_closure_{market_date}.json",
    }


def _event_close_review_complete(market_date: str) -> bool:
    review = read_json(REVIEW_DIR / f"{market_date}.json")
    closure = read_json(STATE / f"close_review_closure_{market_date}.json")
    review_status = review.get("review") or {}
    evidence_status = str(closure.get("review_evidence_status") or review_status.get("review_evidence_status") or "").upper()
    business_status = str(closure.get("business_completion_status") or review_status.get("business_completion_status") or "").upper()
    if evidence_status in {"DEGRADED", "FAIL", "FAILED", "INSUFFICIENT"}:
        return False
    if business_status in {"DEGRADED", "FAIL", "FAILED", "INCOMPLETE", "INSUFFICIENT"}:
        return False
    return (
        review.get("event_type") == "FORMAL_POST_CLOSE_REVIEW"
        and str(review.get("market_date") or market_date) == market_date
        and isinstance(review.get("review"), dict)
        and str(closure.get("status") or "").upper() == "CLOSED"
        and str(closure.get("market_date") or market_date) == market_date
        and str(closure.get("formal_review_path") or "") == f"events/reviews/{market_date}.json"
    )


def close_review_component(current: dict, now=None) -> dict:
    """Apply scheduled-review due-time semantics independently of market phase."""
    event = read_json(POST_MARKET_REVIEW)
    completion = _valid_close_review_completion(current)
    event_date = str(event.get("market_date") or "") if event else ""
    current_closure = current.get("close_review_closure") if isinstance(current, dict) else {}
    if not isinstance(current_closure, dict):
        current_closure = {}
    current_market_date = str(current_closure.get("market_date") or (current or {}).get("market_date") or "")
    closure_file = read_json(STATE / f"close_review_closure_{current_market_date}.json") if current_market_date else {}
    review_file = read_json(REVIEW_DIR / f"{current_market_date}.json") if current_market_date else {}
    review_status = review_file.get("review") or {}
    evidence_status = str(closure_file.get("review_evidence_status") or current_closure.get("review_evidence_status") or review_status.get("review_evidence_status") or "").upper()
    business_status = str(closure_file.get("business_completion_status") or current_closure.get("business_completion_status") or review_status.get("business_completion_status") or "").upper()
    if (
        evidence_status in {"DEGRADED", "FAIL", "FAILED", "INSUFFICIENT"}
        or business_status in {"DEGRADED", "FAIL", "FAILED", "INCOMPLETE", "INSUFFICIENT"}
        or (
            str(current_closure.get("status") or "").upper() == "CLOSED"
            and str(closure_file.get("formal_review_path") or "") == f"events/reviews/{current_market_date}.json"
            and review_file.get("event_type") == "FORMAL_POST_CLOSE_REVIEW"
            and not closure_file.get("review_evidence_status")
            and not closure_file.get("business_completion_status")
        )
    ):
        return {
            "status": "DEGRADED",
            "reason": "close review closure exists but evidence or business completion is not sufficient",
            "market_date": current_market_date,
            "formal_review_market_date": current_market_date,
            "formal_review_path": str(current_closure.get("formal_review_path") or f"events/reviews/{current_market_date}.json"),
            "closure_path": f"data/state/close_review_closure_{current_market_date}.json",
            "review_evidence_status": evidence_status or "UNKNOWN",
            "business_completion_status": business_status or "UNKNOWN",
        }
    if completion and (not event_date or completion["market_date"] >= event_date):
        closure = read_json(STATE / f"close_review_closure_{completion['market_date']}.json")
        review_status = read_json(REVIEW_DIR / f"{completion['market_date']}.json").get("review") or {}
        evidence_status = str(closure.get("review_evidence_status") or review_status.get("review_evidence_status") or "").upper()
        business_status = str(closure.get("business_completion_status") or review_status.get("business_completion_status") or "").upper()
        if evidence_status in {"DEGRADED", "FAIL", "FAILED", "INSUFFICIENT"} or business_status in {"DEGRADED", "FAIL", "FAILED", "INCOMPLETE", "INSUFFICIENT"}:
            return {
                "status": "DEGRADED",
                "reason": "close review closure exists but evidence or business completion is not sufficient",
                "market_date": completion["market_date"],
                "formal_review_market_date": completion["market_date"],
                "formal_review_path": completion["formal_review_path"],
                "closure_path": completion["closure_path"],
                "review_evidence_status": evidence_status or "UNKNOWN",
                "business_completion_status": business_status or "UNKNOWN",
            }
        result = {
            "status": "READY",
            "reason": "canonical close review completion chain is complete",
            "market_date": completion["market_date"],
            "formal_review_market_date": completion["market_date"],
            "formal_review_path": completion["formal_review_path"],
            "closure_path": completion["closure_path"],
            "completion_source": "CURRENT.close_review_closure",
        }
        if event_date and event_date != completion["market_date"]:
            result["market_trigger_market_date"] = event_date
            result["readiness_trigger_status"] = str(event.get("status") or "")
            result["readiness_trigger_source"] = "post_market_review_event"
        return result

    if not event or not event.get("market_close"):
        return {"status": "READY", "reason": "no formal close review is currently required"}
    event_market_date = str(event.get("market_date") or "")
    current_market_date = str(current.get("market_date") or "")
    # A stale/future post-market event is not a valid trigger for the current
    # market date. Reject it at the consumer boundary so an old task completion
    # cannot downgrade or satisfy the current close-review state.
    if (
        event_market_date
        and current_market_date
        and event_market_date > current_market_date
    ):
        return {
            "status": "DEGRADED",
            "reason": "future close review projection ignored; current market date has no valid close-review completion",
            "market_date": current_market_date,
            "invalid_projection_market_date": event_market_date,
        }
    market_date = event_market_date or current_market_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    policy = read_json(ROOT / "config" / "runtime_policy.json") or {}
    due = _review_due_time(policy)
    if due is None:
        return {
            "status": "BLOCKED",
            "reason": "INVALID_SCHEDULED_TRADE_REVIEW_DUE_TIME",
            "market_date": market_date,
        }
    complete = _event_close_review_complete(market_date)
    if complete:
        return {"status": "READY", "reason": "canonical close review chain is complete", "market_date": market_date}
    due_state = _review_due_state(
        market_date,
        str(current.get("market_date") or market_date),
        now or datetime.now(ZoneInfo("Asia/Shanghai")),
        due,
    )
    if due_state == "NOT_DUE_TODAY" and str(event.get("status") or "").upper() == "READY_FOR_REVIEW":
        return {
            "status": "READY",
            "reason": "scheduled_review_not_due",
            "scheduled_review_due_time": due,
            "market_date": market_date,
        }
    if due_state in {"DUE_OR_OVERDUE", "PRIOR_DAY_OVERDUE"} and str(event.get("status") or "").upper() == "READY_FOR_REVIEW":
        return {
            "status": "BLOCKED",
            "reason": "FORMAL_POST_CLOSE_REVIEW_NOT_CANONICALIZED",
            "market_date": market_date,
            "review_path": f"events/reviews/{market_date}.json",
            "closure_path": f"data/state/close_review_closure_{market_date}.json",
        }
    return {
        "status": "READY" if complete else "DEGRADED",
        "reason": "canonical close review chain is complete" if complete else "close review context is not complete",
        "market_date": market_date,
    }
def maintenance_component(maintenance: dict) -> dict:
    raw = str(maintenance.get("status") or "UNKNOWN").upper()
    if raw == "PASS":
        status = "READY"
        reason = "maintenance guard passed"
    elif raw in {"WARN", "DEGRADED"}:
        status = "DEGRADED"
        reason = f"maintenance status={raw}"
    elif raw == "FAIL":
        consistency = str(maintenance.get("system_consistency_status") or "").upper()
        hard_errors = int((maintenance.get("system_consistency") or {}).get("hard_error_count") or 0)
        reconciliation = str((maintenance.get("reconciliation") or {}).get("status") or "").upper()
        if (consistency == "FAIL" and hard_errors > 0) or reconciliation == "FAIL":
            status = "BLOCKED"
            reason = "maintenance blocker reflects a canonical consistency or reconciliation failure"
        else:
            status = "DEGRADED"
            reason = "maintenance-only block; formal analysis capability remains separately evaluated"
    else:
        status = "DEGRADED"
        reason = f"maintenance status={raw}; capability must be evaluated from canonical inputs"
    return {"status": status, "reason": reason, "checked_at": maintenance.get("checked_at")}


def latest_formal_parent_request() -> dict:
    """Return the newest durable Formal Decision parent request."""
    directory = ROOT / "requests" / "live_snapshot"
    candidates = []
    if not directory.exists():
        return {}
    for path in directory.glob("*.json"):
        request = read_json(path)
        if not request or not formal_parent_request(str(request.get("request_id") or "")):
            continue
        stamp = parse_time(request.get("requested_at_beijing") or request.get("request_time_beijing"))
        if stamp is not None:
            candidates.append((stamp, request))
    return max(candidates, key=lambda item: item[0])[1] if candidates else {}


def main() -> int:
    # One canonical Beijing clock for all derived lifecycle decisions.
    # Orphan-gate recovery compares persisted request time with this instant.
    now = datetime.now(TZ)
    data = {}
    read_attempts = {}
    for name, path in FILES.items():
        value, attempts = read_json_with_bounded_retry(path) if name in {"query", "decision"} else (read_json(path), 1)
        data[name] = value
        read_attempts[name] = attempts
    query_read = context_read_contract(FILES["query"], data["query"])
    query_read["retry_attempts"] = read_attempts.get("query", 1)
    query_read["retry_required"] = query_read["status"] in {"VERIFIED_EMPTY", "UNVERIFIED_READ"}
    decision_read = context_read_contract(FILES["decision"], data["decision"])
    decision_read["retry_attempts"] = read_attempts.get("decision", 1)
    decision_read["retry_required"] = decision_read["status"] in {"VERIFIED_EMPTY", "UNVERIFIED_READ"}
    prior = read_json(OUT)
    components = {
        "market": market_component(data["current"]),
        "account": account_component(data["account"], data["current"]),
        "risk": risk_component(data["equity"], data["current"], data["risk_evidence"]),
        "close_review": close_review_component(data["current"]),
        "decision_context": context_component(data["query"], data["decision"]),
        "lifecycle": lifecycle_component(data["current"]),
        "maintenance": maintenance_component(data["maintenance"]),
    }
    # A newer durable parent supersedes every older derived gate. Projections
    # may lag after market-snapshot; never expose the old request as READY.
    active_parent = latest_formal_parent_request()
    active_id = str(active_parent.get("request_id") or "").strip()
    projected_gate = components["decision_context"].get("formal_reply_gate")
    projected_id = str((projected_gate or {}).get("request_id") or "").strip() if isinstance(projected_gate, dict) else ""
    if active_id and projected_id and projected_id != active_id:
        components["decision_context"] = {
            **components["decision_context"],
            "status": "DEGRADED",
            "reason": "current durable Formal Decision request is newer than the derived gate projection",
            "request_bound": False,
            "formal_reply_gate": {
                "request_id": active_id,
                "requested_at_beijing": active_parent.get("requested_at_beijing"),
                "status": "IN_FLIGHT",
                "reply_freezable": False,
                "blockers": ["CURRENT_REQUEST_BOUND_CONTEXT_NOT_PUBLISHED"],
                "source": "durable_parent_request_waiting_for_request_bound_projection",
                "actor_action": "CONTINUE_SAME_REQUEST_SILENTLY",
                "user_output_allowed": False,
                "business_decision_allowed": False,
                "final_content_generation_allowed": False,
                "consumer_status": "REQUEST_BOUND_FACTS_BUILDING",
                "projection_scope": "FORMAL_DECISION_REQUEST",
                "superseded_request_id": projected_id,
            },
        }
    # A non-Formal runtime request (System Review, trade review, or a
    # market wake) must not erase the last request-bound Formal Decision gate.
    # Preserve it only when the durable parent still exists and is still a
    # recognized Formal Decision ingress; never promote the non-formal request
    # itself into a Formal Decision.
    # Reuse the account component in this main-level projection before
    # evaluating a preserved Formal Decision gate.
    account_gate = account_component(data["account"], data["current"])
    current_gate = components["decision_context"].get("formal_reply_gate")
    prior_gate = (prior.get("components") or {}).get("decision_context", {}).get("formal_reply_gate")
    if not components["decision_context"].get("direct_current_main") and not current_gate and isinstance(prior_gate, dict):
        prior_parent = formal_parent_request(prior_gate.get("request_id"))
        if prior_parent:
            prior_request_id = str(prior_gate.get("request_id") or "").strip()
            current_trigger = (data["query"].get("decision_fact_pack") or {}).get("trigger") or {}
            current_query_id = str(current_trigger.get("request_id") or "").strip()
            current_dwp = (data["query"].get("decision_fact_pack") or {}).get("decision_work_package")
            query_bound_to_prior = bool(
                current_query_id
                and current_query_id == prior_request_id
                and isinstance(current_dwp, dict)
            )
            if query_bound_to_prior:
                components["decision_context"]["formal_reply_gate"] = {
                    **prior_gate,
                    "request_bound": True,
                    "projection_preserved_from_non_formal_runtime_request": True,
                    "projection_scope": "FORMAL_DECISION_REQUEST",
                }
            else:
                components["decision_context"]["formal_reply_gate"] = {
                    **prior_gate,
                    "request_bound": False,
                    "status": "IN_FLIGHT",
                    "reply_freezable": False,
                    "blockers": ["REQUEST_BOUND_QUERY_CONTEXT_NOT_PUBLISHED"],
                    "actor_action": "CONTINUE_SAME_REQUEST_SILENTLY",
                    "user_output_allowed": False,
                    "consumer_status": "REQUEST_BOUND_FACTS_BUILDING",
                    "required_problem_ids": [],
                    "required_problem_count": 0,
                    "business_answer_contract": None,
                    "ready_handoff": None,
                    "projection_preserved_from_non_formal_runtime_request": True,
                    "projection_scope": "FORMAL_DECISION_REQUEST",
                }
                if formal_gate_recovery_timeout(prior_gate, now, data["query"]):
                    components["decision_context"]["formal_reply_gate"] = {
                        **components["decision_context"]["formal_reply_gate"],
                        "status": "TERMINAL_FAILURE",
                        "reply_freezable": False,
                        "blockers": ["FORMAL_PARENT_RECOVERY_TIMEOUT"],
                        "actor_action": "TERMINATE_ON_EXPLICIT_FAILURE",
                        "user_output_allowed": True,
                        "consumer_status": "TERMINAL_FAILURE",
                        "projection_scope": "FORMAL_DECISION_REQUEST",
                        "terminal_failure": {
                            "error_class": "MAINTENANCE_INCOMPLETE",
                            "reason": "request-bound query context remained unbound beyond the existing workflow timeout",
                            "requested_at_beijing": prior_gate.get("requested_at_beijing"),
                            "terminated_at_beijing": now.isoformat(timespec="seconds"),
                            "query_context_request_id": "",
                        },
                    }
    # A state-sync run may correctly rebuild the account component while
    # preserving the prior Formal Decision gate because it has no new formal
    # query context.  Once the canonical account fact has converged, remove
    # only the stale account-owned blocker from that preserved projection.
    preserved_gate = components["decision_context"].get("formal_reply_gate")
    stale_account_marker = "ACCOUNT_SYNC_NOT_PERFORMED: latest broker screenshot request has not converged into canonical account_fact"
    if (
        not current_gate
        and isinstance(preserved_gate, dict)
        and account_gate.get("status") != "BLOCKED"
    ):
        preserved_blockers = [
            item for item in (preserved_gate.get("blockers") or [])
            if item != stale_account_marker
        ]
        if len(preserved_blockers) != len(preserved_gate.get("blockers") or []):
            components["decision_context"]["formal_reply_gate"] = {
                **preserved_gate,
                "status": "READY" if not preserved_blockers else preserved_gate.get("status"),
                "reply_freezable": True if not preserved_blockers else preserved_gate.get("reply_freezable"),
                "blockers": preserved_blockers,
                "account_dependency": {
                    "status": account_gate.get("status"),
                    "reason": account_gate.get("reason"),
                    "pending_broker_request": account_gate.get("pending_broker_request"),
                },
            }
    components["decision_context"]["context_read_contract"] = {
        "query_context": query_read,
        "decision_context": decision_read,
        "rule": "EMPTY_TRANSPORT_READ_REQUIRES_SAME_SOURCE_REVERIFY",
    }

    statuses = [x["status"] for x in components.values()]
    # Global consistency health is intentionally independent from the ability
    # to form a Formal Decision.  When the canonical Gross risk, account and
    # market facts are usable, an unrelated consistency hard failure remains
    # visible in its own component but must not suppress the full MASTER
    # decision chain or the independent holding sell chain.  Missing/ambiguous
    # risk, account, or market facts remain fail-closed.
    health_only_maintenance_block = (
        components["maintenance"]["status"] == "BLOCKED"
        and components["risk"]["status"] == "READY"
        and components["account"]["status"] == "READY"
        and components["market"]["status"] == "READY"
        and str(components["maintenance"].get("reason") or "").startswith(
            "maintenance blocker reflects a canonical consistency"
        )
    )
    if "BLOCKED" in statuses and not health_only_maintenance_block:
        overall = "BLOCKED"
    elif "DEGRADED" in statuses or health_only_maintenance_block:
        overall = "DEGRADED"
    else:
        overall = "READY"

    blockers = [name for name, value in components.items() if value["status"] == "BLOCKED"]
    degradations = [name for name, value in components.items() if value["status"] == "DEGRADED"]

    # Separate task continuation from business-fact consumption. A degraded
    # risk/lifecycle projection must be visible and must restrict only the
    # affected fact-dependent decision path; it must not become a global
    # prerequisite for the three independent ETF task chains.
    fact_restrictions = []
    for name in ("risk", "lifecycle"):
        if components[name]["status"] != "READY":
            fact_restrictions.append(name)
    task_continuation = {
        "status": "CONTINUE",
        "formal_tasks_blocked": False,
        "completion_event_report_notification_blocked": False,
        "reason": "E2E degradation is diagnostic and object-scoped; it does not gate the three ETF task chains",
    }
    business_fact_consumption = {
        "status": "RESTRICTED" if fact_restrictions else "AVAILABLE",
        "restricted_components": fact_restrictions,
        "reason": "affected facts require explicit caveat or object-level restriction" if fact_restrictions else "critical business facts are consumable",
    }

    generated_at = datetime.now(TZ).isoformat(timespec="seconds")
    # e2e_status.json has several legitimate rebuild callers (account
    # maintenance, market snapshot recovery, and the watchdog). A caller
    # that checked out an older main state must never overwrite a newer
    # account/risk projection after its bounded rebase.
    projection_identity = {
        "account_updated_at": str(data["account"].get("updated_at") or ""),
        "risk_as_of_transaction_date": str(
            components["risk"].get("reconstruction_as_of_transaction_date") or ""
        ),
        "market_snapshot": str(components["market"].get("snapshot") or ""),
    }
    result = {
        "schema_version": "1.1",
        "generated_at": generated_at,
        "projection_identity": projection_identity,
        "status": overall,
        "purpose": "TOP_LEVEL_SYSTEM_USABILITY_ONLY_NOT_A_TRADING_PERMISSION",
        "decision_rule": "READY=all critical components usable; DEGRADED=analysis possible with explicit caveat; BLOCKED=missing critical fact prevents formal amount/share decision",
        "components": components,
        "blockers": blockers,
        "degradations": degradations,
        "task_continuation": task_continuation,
        "business_fact_consumption": business_fact_consumption,
        "context_read_contract": {
            "query_context": query_read,
            "decision_context": decision_read,
            "rule": "UNVERIFIED_READ_MUST_NOT_BE_TREATED_AS_VERIFIED_EMPTY",
        },
        "safety_boundary": "This state does not create or modify risk permission, Trial/Confirm rules, amounts, sell rules, or execution authority."
    }
    existing = read_json(OUT)
    def identity_rank(document: dict) -> tuple[str, str, str]:
        identity = document.get("projection_identity") or {}
        components = document.get("components") or {}
        account = components.get("account") or {}
        risk = components.get("risk") or {}
        market = components.get("market") or {}
        return (
            str(identity.get("account_updated_at") or account.get("updated_at") or ""),
            str(identity.get("risk_as_of_transaction_date") or risk.get("reconstruction_as_of_transaction_date") or ""),
            str(identity.get("market_snapshot") or market.get("snapshot") or ""),
        )
    if isinstance(existing, dict) and identity_rank(existing) > identity_rank(result):
        print(json.dumps({
            "status": "SKIPPED_STALE_PROJECTION",
            "existing_identity": identity_rank(existing),
            "candidate_identity": identity_rank(result),
        }, ensure_ascii=False))
        return 0
    write_json(OUT, result)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
