from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path

try:
    from trade_review_semantic_guard import normalize_verified_close_data_time, validate_trade_review_presentation_semantics
except ModuleNotFoundError:
    from scripts.trade_review_semantic_guard import normalize_verified_close_data_time, validate_trade_review_presentation_semantics
from statistics import median

from formal_document_structure import case_ownership_is_pending, case_ownership_excludes_auto_mapping, is_transaction_index_row, normalize_transaction_index_notes
from historical_case_closure import audited_item, projected_remark, exact_prior_case_owner
from state_manager import atomic_json_write, build_etf_strategy_risk_metrics, formal_discovery_candidates
try:
    from emergency_market_evidence import validate_external_market_evidence
except ModuleNotFoundError:
    from scripts.emergency_market_evidence import validate_external_market_evidence
try:
    from build_stock_context import active_account_asset_codes, build_managed_position_projection, first, normalize_code, position_metric
except ModuleNotFoundError:
    from scripts.build_stock_context import active_account_asset_codes, build_managed_position_projection, first, normalize_code, position_metric
try:
    from fixed_ratio_position_metrics import refresh_fixed_ratio_metrics
except ModuleNotFoundError:
    from scripts.fixed_ratio_position_metrics import refresh_fixed_ratio_metrics
from sync_formal_files import sync_formal_files, sync_dashboard_projection, latest_canonical_formal_decision, format_position_pnl, overlay_latest_market_prices, fixed_ratio_metrics
from observation_etf_management import (
    ObservationUniverseResourceLimitError,
    persist_monitor_universe,
    validate_observation_management,
)
try:
    from trade_event_temporal_semantics import normalize_trade_event_temporal_fields
except ModuleNotFoundError:
    from scripts.trade_event_temporal_semantics import normalize_trade_event_temporal_fields
try:
    from trade_case_lifecycle_contract import classify_trade_case_state
except ModuleNotFoundError:
    from scripts.trade_case_lifecycle_contract import classify_trade_case_state
try:
    from trade_lifecycle_baseline import initialize_trade_lifecycle_baseline
except ModuleNotFoundError:
    from scripts.trade_lifecycle_baseline import initialize_trade_lifecycle_baseline
try:
    from trade_cross_chain_contract import (validate_trade_cross_chain, merge_trade_reference_evidence,
                                        is_confirmed_independent_trade, TRADE_REFERENCE_FIELDS)
except ModuleNotFoundError:
    from scripts.trade_cross_chain_contract import (validate_trade_cross_chain, merge_trade_reference_evidence,
                                                is_confirmed_independent_trade, TRADE_REFERENCE_FIELDS)


def _persist_formal_opportunity_projection(root: Path, source: dict) -> None:
    """Persist the post-MASTER node opportunity role without promoting Discovery."""
    decision = source.get("business_decision") or source.get("formal_decision") or {}
    reviews = decision.get("etf_opportunity_reviews") or []
    opportunities = []
    for item in reviews:
        if not isinstance(item, dict):
            continue
        status = str(item.get("opportunity_status") or "").strip()
        if status and status != "无机会":
            opportunities.append({
                key: item.get(key) for key in
                ("code", "candidate_code", "candidate_name", "opportunity_status", "conclusion", "reason")
                if item.get(key) not in (None, "")
            })
    binding = source.get("request_bound_fact_binding") or {}
    discovery_path = root / "data/state/formal_discovery_current.json"
    current_discovery = load_json(discovery_path) if discovery_path.exists() else {}
    discovery_generated_at = str(current_discovery.get("generated_at_beijing") or "").strip()
    discovery_snapshot = str(current_discovery.get("latest_snapshot") or "").strip()
    discovery_universe = current_discovery.get("universe_identity")
    discovery_delta = current_discovery.get("discovery_delta_identity")
    opportunity = {
        "schema_version": "1.0",
        "layer": "OPPORTUNITY",
        "producer": "process_state_sync_request.py",
        "read_only": True,
        "market_date": binding.get("market_date") or source.get("market_date") or "",
        "latest_valid_node": source.get("latest_valid_node") or "",
        "latest_snapshot": binding.get("snapshot_id") or source.get("consumed_snapshot") or "",
        "generated_at_beijing": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "status": "DECIDED",
        "opportunity_count": len(opportunities),
        "opportunities": opportunities,
        "decision_owner": "MASTER_FORMAL_DECISION",
        "not_zero_rule": "DECIDED zero is explicit only when the persisted decision has no qualified opportunity",
        "source_request_id": source.get("request_id") or "",
        "source_fingerprint": source.get("fingerprint") or "",
        "source_discovery_generated_at_beijing": discovery_generated_at,
        "source_discovery_latest_snapshot": discovery_snapshot,
        "source_discovery_universe_identity": discovery_universe,
        "source_discovery_delta_identity": discovery_delta,
    }
    atomic_json_write(root / "data/state/formal_opportunity_current.json", opportunity)
    # The review context is a derived consumer of the same formal-layer
    # projections. Keep it bound to the exact Discovery used by the current
    # opportunity projection; never leave an older Discovery copy attached.
    review_path = root / "data/state/review_context.json"
    if review_path.exists():
        review = load_json(review_path)
        if isinstance(review, dict) and str(review.get("market_date") or "") == str(opportunity.get("market_date") or ""):
            review["formal_discovery"] = current_discovery
            review["formal_opportunity"] = opportunity
            review["formal_layer_projection_sync"] = {
                "status": "ALIGNED",
                "discovery_generated_at_beijing": discovery_generated_at,
                "opportunity_source_discovery_generated_at_beijing": discovery_generated_at,
                "synchronized_at_beijing": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
            }
            atomic_json_write(review_path, review)
try:
    from business_decision_source import (
        BUSINESS_DECISION_SOURCE,
        build_formal_completion_from_source,
        project_decision_response,
        source_fingerprint,
        emit_formal_replay_forensic_fingerprint,
        reset_formal_replay_forensic_trace,
        validate_source,
    )
except ModuleNotFoundError:
    from scripts.business_decision_source import (
        BUSINESS_DECISION_SOURCE,
        build_formal_completion_from_source,
        project_decision_response,
        source_fingerprint,
        emit_formal_replay_forensic_fingerprint,
        reset_formal_replay_forensic_trace,
        validate_source,
    )
try:
    from user_visible_presentation import build_formal_decision_presentation_binding
except ModuleNotFoundError:
    from scripts.user_visible_presentation import build_formal_decision_presentation_binding
from formal_file_mutation_gateway import (
    append_managed_line,
    replace_formal_block,
    replace_managed_block as replace_block,
    upsert_formal_line,
    upsert_managed_line,
    write_formal_text_if_changed,
)
try:
    from lifecycle_state import build_lifecycle_projection
except ModuleNotFoundError:
    from scripts.lifecycle_state import build_lifecycle_projection
try:
    from build_post_market_review import build_close_data_contract
except ModuleNotFoundError:
    from scripts.build_post_market_review import build_close_data_contract
try:
    from review_prerequisite_lifecycle import (
        build_unrecoverable_review_event,
        terminal_experience_line,
        validate_unrecoverable_assessment,
    )
except ModuleNotFoundError:
    from scripts.review_prerequisite_lifecycle import (
        build_unrecoverable_review_event,
        terminal_experience_line,
        validate_unrecoverable_assessment,
    )

ROOT = Path(os.environ.get("ETF_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()
SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")
DASHBOARD = ROOT / "ETF当前状态_DASHBOARD.md"
ARCHIVE = ROOT / "ETF市场行情档案_2026.md"
EXPERIENCE = ROOT / "ETF交易复盘与经验库_2026.md"
ACCOUNT = ROOT / "data/state/account_fact.json"
CANONICAL_INGRESS_SUBMITTED = "CANONICAL_INGRESS_SUBMITTED"
CANONICAL_INGRESS_FAILED_EXPLICITLY = "CANONICAL_INGRESS_FAILED_EXPLICITLY"
CANONICAL_INGRESS_NOT_APPLICABLE = "CANONICAL_INGRESS_NOT_APPLICABLE"
FORMAL_OPPORTUNITY_STATUSES = {"无机会", "观察机会", "Trial机会", "Confirm机会"}
FORMAL_HOLDING_LIFECYCLES = {"持有管理", "降低风险", "退出"}
FORMAL_LIFECYCLE_COMPATIBILITY_TERMS = {
    "观察", "Trial", "Confirm", "持有", "持有管理", "持仓管理", "降低风险", "退出",
    "ACTIVE_TRIAL", "RESOLVED",
}
START = "<!-- AUTO_STATE_SYNC_START -->"
END = "<!-- AUTO_STATE_SYNC_END -->"
TRADE_START = "<!-- AUTO_TRADE_EVENTS_START -->"
TRADE_END = "<!-- AUTO_TRADE_EVENTS_END -->"
CASE_START = "<!-- AUTO_CASE_INTAKE_START -->"
CASE_END = "<!-- AUTO_CASE_INTAKE_END -->"
REVIEW_ARCHIVE_START = "<!-- AUTO_POST_CLOSE_REVIEW_FACTS_START -->"
REVIEW_ARCHIVE_END = "<!-- AUTO_POST_CLOSE_REVIEW_FACTS_END -->"
REVIEW_EXPERIENCE_START = "<!-- AUTO_POST_CLOSE_REVIEW_CASES_START -->"
REVIEW_EXPERIENCE_END = "<!-- AUTO_POST_CLOSE_REVIEW_CASES_END -->"
CASE_DETAILS_START = "<!-- AUTO_CASE_DETAILS_START -->"
CASE_DETAILS_END = "<!-- AUTO_CASE_DETAILS_END -->"
REVIEW_UNAVAILABLE_START = "<!-- AUTO_REVIEW_PREREQUISITE_UNAVAILABLE_START -->"
REVIEW_UNAVAILABLE_END = "<!-- AUTO_REVIEW_PREREQUISITE_UNAVAILABLE_END -->"


@contextmanager
def account_snapshot_transaction(root: Path):
    """Protect account sync writes without reading the entire state/event tree."""
    fixed_paths = [
        root / "data/state/account_fact.json",
        root / "data/state/CURRENT.json",
        root / "data/state/review_context.json",
        root / "data/state/formal_opportunity_current.json",
        root / "data/state/etf_strategy_equity.json",
        root / "data/state/fixed_ratio_position_metrics.json",
        root / "data/state/execution_quality.json",
        root / "data/state/maintenance_health.json",
        root / "config/market/etf_monitor_universe.json",
        root / "ETF当前状态_DASHBOARD.md",
        root / "ETF市场行情档案_2026.md",
        root / "ETF交易复盘与经验库_2026.md",
    ]
    snapshot = {path: path.read_bytes() for path in fixed_paths if path.exists()}
    baseline_tracked = set()
    baseline_untracked = set()
    try:
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        for line in status:
            rel = line[3:].strip()
            if line.startswith("?? "):
                baseline_untracked.add(rel)
            else:
                baseline_tracked.add(rel)
    except (OSError, subprocess.CalledProcessError):
        # Local callers may not run inside a Git checkout; fixed-path snapshots
        # still preserve the original rollback contract for canonical files.
        baseline_tracked = set()
        baseline_untracked = set()
    try:
        yield
    except Exception:
        # Restore known canonical files from byte snapshots.
        for path, content in snapshot.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        # Remove new event/state files and restore tracked files created by this
        # transaction without recursively reading the whole repository.
        try:
            status = subprocess.run(
                ["git", "status", "--porcelain", "--untracked-files=all"],
                cwd=root,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.splitlines()
            for line in status:
                rel = line[3:].strip()
                if line.startswith("?? "):
                    if rel not in baseline_untracked and (
                        rel.startswith("events/") or rel.startswith("data/state/")
                    ):
                        (root / rel).unlink(missing_ok=True)
                elif rel not in baseline_tracked:
                    subprocess.run(
                        ["git", "checkout", "--", rel],
                        cwd=root,
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
        except (OSError, subprocess.CalledProcessError):
            pass
        raise

def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def safe_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _account_snapshot_identity(request: dict, supplied: dict) -> str:
    """Return a stable identity for one complete broker snapshot batch."""
    payload = {
        "request_id": str(request.get("request_id") or ""),
        "source_fingerprint": str(request.get("_source_fingerprint") or request.get("source_fingerprint") or ""),
        "account_updated_at": str(request.get("account_updated_at") or request.get("submitted_at_beijing") or ""),
        "account": supplied,
    }
    digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:20]
    return f"acctsnap-{digest}"


def parse_time(text: object) -> datetime | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI)
    return dt.astimezone(SHANGHAI)

def should_project_formal_decision_current_state(request: dict, decision_id: str, root: Path = ROOT) -> bool:
    """Historical replay may project current state only when it is the unique latest decision."""
    if request.get("_historical_replay") is not True:
        return True
    decision_id = str(decision_id or "").strip()
    decision_dir = root / "events" / "decisions"
    if not decision_id or not decision_dir.is_dir():
        return False

    records = []
    for path in decision_dir.glob("*.json"):
        try:
            event = load_json(path)
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            return False
        if str(event.get("event_type") or "").upper() != "FORMAL_DECISION":
            continue
        decision = event.get("formal_decision") or event.get("decision") or {}
        if not isinstance(decision, dict):
            return False
        event_id = str(event.get("decision_id") or decision.get("decision_id") or "").strip()
        stamp = (
            event.get("decision_time_beijing")
            or event.get("decision_effective_at_beijing")
            or decision.get("decision_time")
            or decision.get("decision_effective_at_beijing")
            or event.get("recorded_at_beijing")
        )
        parsed = parse_time(stamp)
        if not event_id or parsed is None:
            return False
        records.append((parsed, event_id))

    matching = [stamp for stamp, event_id in records if event_id == decision_id]
    if len(matching) != 1:
        return False
    target_time = matching[0]
    # Equal-time decisions are ambiguous unless they are the same unique event.
    return not any(
        event_id != decision_id and stamp >= target_time
        for stamp, event_id in records
    )


def project_current_formal_action(
    account: dict,
    request: dict,
    decision_id: str,
    root: Path = ROOT,
) -> tuple[bool, bool]:
    """Project a current action without letting stale historical replay roll state back."""
    if not should_project_formal_decision_current_state(request, decision_id, root):
        return False, False
    decision = request.get("formal_decision") or {}
    prior_action = account.get("formal_action") or {}
    same_executed_decision = (
        str(prior_action.get("decision_id") or "") == decision_id
        and str(prior_action.get("execution_status") or "").upper() == "EXECUTED"
    )
    if same_executed_decision:
        return True, False
    next_action = {
        "action": decision.get("action") or decision.get("amount_action") or "",
        "quantity": decision.get("quantity"),
        "decision_id": decision_id,
        "decision_time": decision.get("decision_time") or decision.get("data_as_of_beijing") or datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "source": "CHATGPT_FORMAL_DECISION",
        "lifecycle": decision.get("lifecycle"),
        "applicable_object": decision.get("candidate_code") or decision.get("code") or "",
        "validity": "ACTIVE",
        "execution_status": "PENDING",
    }
    if next_action == prior_action:
        return True, False
    account["formal_action"] = next_action
    return True, True



def latest_formal_review_decision(root: Path) -> dict:
    """Return the latest canonical post-close review as a display projection."""
    review_dir = root / "events" / "reviews"
    candidates = []
    for path in review_dir.glob("*.json") if review_dir.exists() else []:
        try:
            event = load_json(path)
            review = event.get("review") or event.get("formal_review") or {}
            stamp = parse_time(review.get("reviewed_at_beijing") or event.get("updated_at_beijing") or event.get("account_updated_at"))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            continue
        if not stamp or not isinstance(review, dict):
            continue
        lifecycle = review.get("lifecycle")
        if isinstance(lifecycle, dict):
            lifecycle = "；".join(f"{key}：{value}" for key, value in lifecycle.items())
        candidates.append((stamp, {
            "risk_permission": review.get("risk_permission") or "未提供",
            "lifecycle": lifecycle or "未提供",
            "main_candidate": review.get("main_candidate") or "无新的主候选。",
            "amount_action": review.get("action") or review.get("amount_action") or "未提供",
            "decisive_reason": review.get("zero_amount_decisive_reason") or review.get("decisive_reason") or "未提供",
            "data_as_of_beijing": (review.get("data_time") or {}).get("a_share_effective_close_beijing") or review.get("reviewed_at_beijing") or "未提供",
        }))
    return max(candidates, key=lambda item: item[0])[1] if candidates else {}


def _settlement_obligation_key(item: dict) -> str:
    economic_fields = (
        "obligation_type", "security_code", "quantity", "subscription_price", "required_cash"
    )

    def normalized_value(key: str) -> str:
        value = item.get(key)
        if key in {"quantity", "subscription_price", "required_cash"}:
            number = safe_float(value)
            if number is not None:
                return format(number, ".12g")
        return str(value or "").strip()

    economic_values = [normalized_value(key) for key in economic_fields]
    # Economic identity is authoritative only when every field required to
    # distinguish an obligation is present. Partial records must retain an
    # explicit ingress identity instead of being merged by a weak key.
    if all(economic_values):
        return "economic:" + "|".join(economic_values)

    explicit = str(item.get("obligation_id") or item.get("idempotency_key") or "").strip()
    if explicit:
        return "explicit:" + explicit

    # Keep incomplete records addressable without colliding with a complete
    # economic obligation.
    return "unidentified:" + "|".join(economic_values)


def _settlement_status(item: dict) -> str:
    return str(item.get("status") or "").upper().replace("-", "_").replace(" ", "_")


def _canonicalize_settlement_account(account: dict) -> dict:
    """Derive settlement cash from confirmed obligations; request derived values are hints only."""
    obligations = account.get("settlement_obligations")
    if obligations is None:
        obligations = []
    if not isinstance(obligations, list):
        raise ValueError("settlement_obligations must be a list")
    normalized = []
    for raw in obligations:
        if not isinstance(raw, dict):
            continue
        item = json.loads(json.dumps(raw))
        item["status"] = _settlement_status(item) or "PENDING"
        item.setdefault("pit_timestamp", item.get("updated_at") or account.get("updated_at") or "")
        item.setdefault("source", account.get("source") or "ACCOUNT_FACT")
        item.setdefault("obligation_type", "SETTLEMENT")
        normalized.append(item)
    account["settlement_obligations"] = normalized
    active = {"PENDING", "PENDING_PAYMENT", "DEADLINE_PASSED_UNCONFIRMED", "UNCONFIRMED_DEADLINE_PASSED"}
    reserved = round(sum(safe_float(x.get("required_cash")) or 0.0 for x in normalized if _settlement_status(x) in active), 2)
    cash = safe_float(account.get("cash"))
    account["reserved_cash_for_settlement"] = reserved
    account["deployable_cash"] = round(max((cash or 0.0) - reserved, 0.0), 2) if cash is not None else None
    account["settlement_cash_shortfall"] = round(max(reserved - (cash or 0.0), 0.0), 2) if cash is not None else None
    if reserved and cash is not None and cash < reserved:
        account["settlement_constraint_status"] = "INSUFFICIENT_CASH"
    elif any(_settlement_status(x) in {"DEADLINE_PASSED_UNCONFIRMED", "UNCONFIRMED_DEADLINE_PASSED"} for x in normalized):
        account["settlement_constraint_status"] = "DEADLINE_PASSED_UNCONFIRMED"
    elif reserved:
        account["settlement_constraint_status"] = "RESERVED"
    else:
        account["settlement_constraint_status"] = "NONE"
    return account


def _merge_settlement_obligations(prior: dict, supplied: dict) -> list[dict]:
    prior_items = prior.get("settlement_obligations") or []
    incoming_items = supplied.get("settlement_obligations")
    if incoming_items is None:
        return json.loads(json.dumps(prior_items))
    by_key = {_settlement_obligation_key(x): json.loads(json.dumps(x)) for x in prior_items if isinstance(x, dict)}
    rank = {"PENDING": 1, "PENDING_PAYMENT": 1, "DEADLINE_PASSED_UNCONFIRMED": 2, "UNCONFIRMED_DEADLINE_PASSED": 2, "SETTLED": 3, "CANCELLED": 3, "RELEASED": 3}
    for item in incoming_items:
        if not isinstance(item, dict):
            continue
        key = _settlement_obligation_key(item)
        old = by_key.get(key)
        if old and rank.get(_settlement_status(old), 0) > rank.get(_settlement_status(item), 0):
            continue
        merged = json.loads(json.dumps(old or {}))
        for field, value in item.items():
            if value is not None:
                merged[field] = json.loads(json.dumps(value))
        by_key[key] = merged
    return list(by_key.values())


def _annotate_confirmed_ipo_origins(account: dict) -> None:
    confirmed = {str(x.get("security_code") or "") for x in (account.get("settlement_obligations") or []) if _settlement_status(x) in {"SETTLED", "CANCELLED", "RELEASED"} and str(x.get("obligation_type") or "").upper() == "IPO_ALLOTMENT_PAYMENT"}
    for position in account.get("positions") or []:
        if str(position.get("code") or "") in confirmed:
            position["origin"] = "IPO_ALLOTMENT_ORIGIN"
            position["origin_fact"] = "confirmed_settlement_obligation"

def latest_formal_risk_fact() -> dict:
    review_dir = ROOT / "events" / "reviews"
    candidates = []
    if review_dir.exists():
        for path in review_dir.glob("*.json"):
            try:
                event = load_json(path)
            except Exception:
                continue
            review = event.get("review") or event.get("formal_review") or {}
            fact = review.get("etf_strategy_known_net") or {}
            risk = safe_float(fact.get("etf_strategy_risk_rate_pct"))
            equity = safe_float(fact.get("known_net_strategy_equity"))
            pnl = safe_float(fact.get("known_net_cumulative_pnl"))
            updated = parse_time(event.get("updated_at_beijing") or event.get("account_updated_at"))
            if risk is None or equity is None or updated is None:
                continue
            calculated = (pnl / 200000.0 * 100.0) if pnl is not None else ((equity / 200000.0 - 1.0) * 100.0)
            if abs(calculated - risk) > 0.03:
                continue
            candidates.append((updated, {
                "risk_rate_pct": risk,
                "strategy_equity_known_net": equity,
                "cumulative_pnl_known_net": pnl,
                "market_date": event.get("market_date") or review.get("market_date"),
                "updated_at_beijing": updated.isoformat(timespec="seconds"),
                "source": str(path.relative_to(ROOT)).replace("\\", "/"),
            }))
    return max(candidates, key=lambda x: x[0])[1] if candidates else {}


def pct(new, old):
    new_v, old_v = safe_float(new), safe_float(old)
    if new_v is None or old_v in (None, 0.0):
        return None
    return round((new_v / old_v - 1.0) * 100.0, 4)



def money(v: object) -> str:
    try:
        return f"{float(v):,.2f}元"
    except Exception:
        return "—"


def display_name(p: dict) -> str:
    return f"{p.get('name', '')}（{p.get('code', '')}）"


def sync_current_account_mirror(root: Path, account: dict) -> None:
    """Keep CURRENT's account summary aligned with canonical account_fact."""
    current_path = root / "data" / "state" / "CURRENT.json"
    current = load_json(current_path) if current_path.exists() else {}
    current["account_fact"] = {
        key: account.get(key, "")
        for key in (
            "status", "updated_at", "source", "cash",
            "reserved_cash_for_settlement", "deployable_cash",
            "settlement_constraint_status",
            "account_snapshot_id",
            "account_snapshot_version", "account_summary_status", "account_summary_as_of_beijing",
            "account_positions_status", "cash_fact_status", "cash_precision",
        )
    }
    current["settlement_obligations"] = account.get("settlement_obligations") or []
    current["reserved_cash_for_settlement"] = account.get("reserved_cash_for_settlement", 0)
    current["deployable_cash"] = account.get("deployable_cash")
    current["needs_account_update"] = account.get("status") != "VALID"
    # Keep the top-level CURRENT account reference authoritative after every
    # canonical account ingress.  The nested mirror alone is insufficient for
    # consumers that read the compact CURRENT projection.
    current["account_fact_path"] = "data/state/account_fact.json"
    current["account_fact_updated_at"] = account.get("updated_at", "")
    current["account_fact_source"] = account.get("source", "")
    current["account_fact_status"] = account.get("status", "")
    current["account_fact_reference_synced_at"] = datetime.now(SHANGHAI).isoformat(timespec="seconds")
    current["account_snapshot_id"] = account.get("account_snapshot_id", "")
    current["account_snapshot_version"] = account.get("account_snapshot_version", "")
    atomic_json_write(current_path, current)



def build_dashboard_block(account: dict, decision: dict | None, request: dict) -> str:
    positions = overlay_latest_market_prices(ROOT, account.get("positions") or [])
    fixed_ratio_records = refresh_fixed_ratio_metrics(ROOT, {**account, "positions": positions})
    membership = active_account_asset_codes(ROOT, account)
    etfs = [p for p in positions if normalize_code(p.get("code")) in membership["etf"]]
    stocks = [p for p in positions if normalize_code(p.get("code")) in membership["stocks"]]
    others = [p for p in positions if normalize_code(p.get("code")) in membership.get("other", set())]
    etf_pnl = sum(position_metric(p, "pnl", "holding_pnl") for p in etfs)
    # Current formal risk is projected from the shared Gross canonical owner.
    # Review Known-net facts remain historical PIT compatibility evidence only.
    formal_risk = build_etf_strategy_risk_metrics(ROOT)
    risk_rate = safe_float(formal_risk.get("etf_strategy_risk_pct"))
    formal_risk_equity = safe_float(formal_risk.get("strategy_equity_known_net"))
    if risk_rate is None:
        risk_rate = etf_pnl / 200000.0 * 100.0
    total_asset = float(account.get("total_asset") or 0)
    exposure = (float(account.get("stock_market_value") or 0) / total_asset * 100.0) if total_asset else 0.0
    scenario = request.get("interaction_scenario") or "UNSPECIFIED"
    lines = ["## 云端实时状态（自动同步）", "", f"> 更新时间：{account.get('updated_at','')}  ", f"> 来源：{account.get('source','')}  ", f"> 场景：{scenario}  ", "> 本区块只同步已确认账户事实与ChatGPT已形成的正式决策；自动程序不得自行推导交易权限或下单。", "", "|项目|最新事实|", "|-|-|", f"|总资产|{money(account.get('total_asset'))}|", f"|股票市值|{money(account.get('stock_market_value'))}|", f"|可用资金|{money(account.get('cash'))}|", f"|账户持仓盈亏|{money(account.get('holding_pnl'))}|", f"|当日盈亏|{money(account.get('daily_pnl'))}（{format(float(account['daily_pnl_pct']), '+.2f') + '%' if account.get('daily_pnl_pct') is not None else '—'}）|", f"|账户总风险暴露率|约{exposure:.2f}%|", f"|ETF持仓浮动盈亏|{money(etf_pnl)}|", *(([f"|ETF策略Gross权益|{money(formal_risk_equity)}|"] if formal_risk_equity is not None else [])), f"|ETF策略当前正式风险率|约{risk_rate:.2f}%（Gross canonical；Known-net仅作历史兼容）|", "", "### 当前持仓事实", "", "|标的|数量|成本|现价|市值|浮动盈亏|当前收益率|最高收益率|回落幅度|行情快照时间|", "|-|-:|-:|-:|-:|-:|-:|-:|-:|-:|"]
    for p in positions:
        if int(p.get("quantity") or 0) <= 0:
            continue
        code = str(p.get("code") or "").strip()
        current_return, highest_return, drawdown, snapshot_time = fixed_ratio_metrics(
            p, fixed_ratio_records.get(code)
        )
        # Fixed-ratio columns are canonical metrics; never substitute account
        # P&L amounts for the high-water percentage.
        lines.append(f"|{display_name(p)}|{int(p.get('quantity') or 0):,}|{float(p.get('cost') or p.get('cost_price') or 0):.3f}|{position_metric(p, 'current_price', 'last_price'):.3f}|{money(p.get('market_value'))}|{format_position_pnl(p)}|{current_return}|{highest_return}|{drawdown}|{snapshot_time}|")
    universe = load_json(ROOT / "config/market/etf_monitor_universe.json")
    names = {str(item.get('code')): str(item.get('name') or item.get('code')) for item in (universe.get("objects") or []) if item.get('code')}
    observed = [
        f"{item.get('name') or item.get('code')}（{item.get('code')})"
        for item in (universe.get("objects") or [])
        if str(item.get("identity_role") or "").upper() == "OBSERVATION"
        and str(item.get('code') or "") not in membership["etf"]
    ]
    lines += ["", f"持仓ETF：{'、'.join(display_name(p) for p in etfs) or '无'}。", f"账户个股：{'、'.join(display_name(p) for p in stocks) or '无'}。",
        f"账户其他证券：{'、'.join(display_name(p) for p in others) or '无'}。", f"观察ETF：{'、'.join(observed) or '无'}。"]
    if decision:
        title = "最近一次正式决策"
        lifecycle_lines = _managed_lifecycle_lines(decision.get("lifecycle"), account)
        lifecycle_block = ["- 生命周期："] + lifecycle_lines if lifecycle_lines else [f"- 生命周期：{decision.get('lifecycle','未提供')}"]
        lines += ["", f"### {title}", "", f"- 风险许可：{decision.get('risk_permission','未提供')}", *lifecycle_block, f"- 唯一主候选：{decision.get('main_candidate','无新的主候选。')}", f"- 金额与动作：{decision.get('amount_action','未提供')}", f"- 最大风险或0元主因：{decision.get('decisive_reason','未提供')}", f"- 决策数据时点：{decision.get('data_as_of_beijing','未提供')}"]
    else:
        lines += ["", "最近一次正式决策未随本次同步请求提供；脚本不自行推断，保留人工/ChatGPT正式决议。"]
    lines += ["", f"同步请求：`{request.get('request_id','')}`。"]
    lifecycle = build_lifecycle_projection(ROOT)
    lines += ["", "### 当前有效生命周期", ""]
    active_trials = [
        item for item in (lifecycle.get("active_lifecycles") or [])
        if item.get("lifecycle_status") == "ACTIVE_TRIAL"
    ]
    lines += ["#### 当前有效Trial"]
    if active_trials:
        for item in active_trials:
            state = "已逾期，需由最近正式决策覆盖" if item.get("overdue") else (
                "已到本节点，需形成正式决议" if item.get("decision_due") else "继续处理中"
            )
            lines.append(
                f"- {item.get('security_name') or item.get('security_code')}（{item.get('security_code')}）："
                f"{state}；形成于{item.get('start_market_date')}；当前T+{item.get('current_t_plus')}；"
                f"下一复核节点为{item.get('next_lifecycle_node')}。"
            )
    else:
        lines.append("- 当前没有由正式决策与真实成交事实共同确认的有效Trial。")

    decision_lifecycle = decision.get("lifecycle") if decision else None
    lifecycle_items = []
    if isinstance(decision_lifecycle, dict):
        lifecycle_items = [
            f"- {security}：{str(action).strip()}"
            for security, action in decision_lifecycle.items()
            if str(action or "").strip()
            and any(token in str(action) for token in ("Trial", "Confirm", "确认部署", "试探性部署"))
        ]
    elif isinstance(decision_lifecycle, str) and any(
        token in decision_lifecycle for token in ("Trial", "Confirm", "确认部署", "试探性部署")
    ):
        lifecycle_items = [f"- 最近正式决策：{decision_lifecycle.strip()}"]
    lines += ["", "#### 当前Trial/Confirm判断"]
    lines.extend(lifecycle_items or ["- 最近正式决策未形成明确的Trial或Confirm判断。"])

    lines += ["", "#### 当前持仓生命周期"]
    holding_lines = _managed_lifecycle_lines(decision.get("lifecycle"), account) if decision else []
    lines.extend(holding_lines or ["- 当前没有可由最近正式决策确认的持仓管理生命周期；实际持仓仍以账户事实为准。"])
    lines += ["", "说明：本区域是正式决策与真实账户/成交事实的只读投影，不产生交易权限，不代表实际成交。"]
    return "\n".join(lines)


def _snapshot_fact_times(snapshot: dict) -> list[datetime]:
    """Return all provider/row market-fact times carried by a snapshot."""
    values = []
    for value in (snapshot.get("provider_as_of"), snapshot.get("provider_as_of_beijing"), snapshot.get("as_of_beijing")):
        parsed = parse_time(value)
        if parsed is not None:
            values.append(parsed)
    for row in snapshot.get("rows") or []:
        if not isinstance(row, dict):
            continue
        for key in ("as_of_beijing", "provider_as_of_beijing", "provider_timestamp"):
            parsed = parse_time(row.get(key))
            if parsed is not None:
                values.append(parsed)
    return values

def _manual_completion_parent_request(request: dict) -> dict:
    """Load and validate the durable parent request for manual formal completion."""
    parent_id = str(request.get("parent_request_id") or "").strip()
    if not parent_id or any(part in parent_id for part in ("/", "\\", "..")):
        raise ValueError("manual formal completion requires a safe parent request identity")
    parent_path = ROOT / "requests" / "live_snapshot" / f"{parent_id}.json"
    if not parent_path.exists():
        raise ValueError("manual formal completion parent request is not durable")
    parent = load_json(parent_path)
    if str(parent.get("request_id") or "").strip() != parent_id:
        raise ValueError("manual formal completion parent request identity mismatch")
    intent = str(parent.get("intent") or parent.get("query_intent") or "").strip().upper()
    if intent not in {"EXPLICIT_LATEST", "FORMAL_INTRADAY_ANALYSIS"}:
        raise ValueError("manual formal completion parent is not a formal market request")
    if not (
        parent.get("require_post_request_snapshot") is True
        or parent.get("require_post_request_current") is True
    ):
        raise ValueError("manual formal completion parent does not require post-request market facts")
    if parse_time(parent.get("requested_at_beijing") or parent.get("request_time_beijing") or parent.get("requested_at_utc")) is None:
        raise ValueError("manual formal completion parent request time is invalid")
    return parent


def _manual_completion_snapshot_is_post_request(parent: dict, snapshot: dict) -> bool:
    """Apply the same effective-time lower bound used by decision freshness."""
    requested = parse_time(
        parent.get("requested_at_beijing")
        or parent.get("request_time_beijing")
        or parent.get("requested_at_utc")
    )
    captured = parse_time(snapshot.get("captured_at_beijing") or snapshot.get("captured_at"))
    provider = parse_time(snapshot.get("provider_as_of") or snapshot.get("provider_as_of_beijing"))
    effective = min([value for value in (captured, provider) if value is not None], default=None)
    return bool(requested and effective and effective >= requested)


def _manual_completion_envelope_pit_ready(request: dict, parent: dict, parent_request_id: str) -> bool:
    """Validate immutable request-bound PIT closure captured when the formal conclusion was built."""
    closure = request.get("request_bound_pit_closure") or {}
    requested = str(parent.get("requested_at_beijing") or parent.get("request_time_beijing") or "").strip()
    return bool(
        isinstance(closure, dict)
        and str(closure.get("parent_request_id") or "").strip() == str(parent_request_id or "").strip()
        and str(closure.get("status") or "").upper() == "READY"
        and closure.get("request_scoped_pit_resolved") is True
        and str(closure.get("decision_request_time") or "").strip() == requested
        and closure.get("refresh_mode") in {"QUERY_TIME_IMMEDIATE_REFRESH", "REUSED_REQUEST_BOUND_FACTS"}
        and closure.get("freshness_status") in {"DIRECT", "REUSED", "READY"}
    )


def _manual_completion_request_bound_pit_ready(query_context: dict, parent_request_id: str) -> bool:
    """Accept the existing request-bound query-time PIT closure without inventing a new snapshot.

    A prior canonical A-share snapshot may remain the legal comparison/PIT base
    outside the A-share session while query-time providers resolve the new
    request's current market facts.  Persistence may use that combination only
    when the existing decision packet is bound to the same parent request and
    its action gate explicitly says the request-scoped PIT is resolved.
    """
    packet = query_context.get("decision_fact_pack") or {}
    trigger = packet.get("trigger") or {}
    action = packet.get("formal_action_readiness") or {}
    freshness = query_context.get("freshness_assurance") or {}
    return bool(
        str(trigger.get("request_id") or "").strip() == str(parent_request_id or "").strip()
        and action.get("ready") is True
        and str(action.get("status") or "").upper() == "READY"
        and action.get("request_scoped_pit_resolved") is True
        and freshness.get("decision_request_time")
        and freshness.get("refresh_mode") in {"QUERY_TIME_IMMEDIATE_REFRESH", "REUSED_REQUEST_BOUND_FACTS"}
        and freshness.get("status") in {"DIRECT", "REUSED", "READY"}
    )


def _snapshot_is_valid_for_decision(market_date: str, snapshot: dict, market_fact_cutoff: datetime, availability_cutoff: datetime) -> tuple[bool, str]:
    """Validate independent market-fact and snapshot-availability cutoffs."""
    if snapshot.get("market_date") != market_date or snapshot.get("quality_status") != "PASS":
        return False, "SNAPSHOT_IDENTITY_OR_QUALITY_INVALID"
    captured = parse_time(snapshot.get("captured_at_beijing") or snapshot.get("captured_at"))
    if captured is None or captured > availability_cutoff:
        return False, "SNAPSHOT_NOT_AVAILABLE_BY_PERSISTENCE_BOUNDARY"
    if any(value > market_fact_cutoff for value in _snapshot_fact_times(snapshot)):
        return False, "SNAPSHOT_MARKET_FACT_AFTER_DECISION_CUTOFF"
    return True, ""

def select_point_in_time_snapshot(market_date: str, decision_time: str, *, availability_time: str = "", consumed_snapshot: str = "") -> tuple[str, dict, str]:
    """Select a legal snapshot using separate fact and availability clocks."""
    market_fact_cutoff = parse_time(decision_time)
    availability_cutoff = parse_time(availability_time) or datetime.now(SHANGHAI)
    if not market_date or market_fact_cutoff is None:
        return "", {}, "NO_VALID_DECISION_TIME"
    candidates = []
    snapshot_dir = ROOT / "data/market/snapshots"
    if consumed_snapshot:
        candidate_path = (ROOT / consumed_snapshot).resolve()
        if ROOT not in candidate_path.parents or not candidate_path.exists():
            return "", {}, "CONSUMED_SNAPSHOT_REFERENCE_INVALID"
        paths = [candidate_path]
    else:
        paths = sorted(snapshot_dir.glob(f"{market_date}_*.json"))
    for path in paths:
        try:
            snap = load_json(path)
        except Exception:
            continue
        valid, reason = _snapshot_is_valid_for_decision(market_date, snap, market_fact_cutoff, availability_cutoff)
        if not valid:
            if consumed_snapshot:
                return "", {}, reason
            continue
        captured = parse_time(snap.get("captured_at_beijing") or snap.get("captured_at"))
        if captured is not None:
            candidates.append((captured, path, snap))
    if not candidates:
        return "", {}, "NO_PRIOR_SNAPSHOT"
    _, path, snap = max(candidates, key=lambda x: x[0])
    status = "CONSUMED_SNAPSHOT_VALIDATED" if consumed_snapshot else "POINT_IN_TIME_SNAPSHOT_TWO_CLOCK_VALIDATED"
    return str(path.relative_to(ROOT)).replace("\\", "/"), snap, status
def build_comparison_snapshot(snapshot: dict) -> dict:
    universe = load_json(ROOT / "config/market/etf_monitor_universe.json")
    names = {str(x.get("code")): str(x.get("name")) for x in (universe.get("objects") or []) if x.get("code")}
    rows = {str(x.get("symbol")): x for x in (snapshot.get("rows") or []) if x.get("quality_status") == "PASS"}
    changes = [safe_float(rows[c].get("change_pct")) for c in names if c in rows]
    changes = [x for x in changes if x is not None]
    med = median(changes) if changes else None
    sh = safe_float((rows.get("000001") or {}).get("change_pct"))
    cyb = safe_float((rows.get("399006") or {}).get("change_pct"))
    items = []
    for code, name in names.items():
        row = rows.get(code)
        if not row:
            continue
        change = safe_float(row.get("change_pct"))
        items.append({"code": code, "name": name, "display_name": f"{name}（{code}）", "as_of_beijing": row.get("as_of_beijing"), "price": row.get("close"), "change_pct": change, "vs_universe_median_pct_points": round(change - med, 4) if change is not None and med is not None else None, "vs_shanghai_pct_points": round(change - sh, 4) if change is not None and sh is not None else None, "vs_chinext_pct_points": round(change - cyb, 4) if change is not None and cyb is not None else None})
    ranked = sorted([x for x in items if x.get("change_pct") is not None], key=lambda x: x["change_pct"], reverse=True)
    rank_map = {x["code"]: i + 1 for i, x in enumerate(ranked)}
    for item in items:
        item["descriptive_daily_return_rank"] = rank_map.get(item["code"])
    comparison = {
        "as_of_beijing": snapshot.get("captured_at_beijing"),
        "market_phase": snapshot.get("market_phase"),
        "etf_count": len(items),
        "items": items,
        "state_persistence": build_state_persistence_projection(snapshot, names),
        "interpretation_rule": "保留正式决策时点的全ETF横截面证据；EVENT/DELTA 与 STATE/PERSISTENCE 并存用于后续买入候选与已有持仓卖出链的证据消费。当日涨跌排名只是描述维度，不是资本效率评分，不生成轮动动作。",
    }
    return comparison


def build_state_persistence_projection(snapshot: dict, names: dict[str, str]) -> dict:
    """Project existing multi-horizon context into the formal comparison evidence.

    This is not a new state store: the existing market_structure_context remains
    the canonical owner.  The projection is strictly PIT-bounded and fail-safe.
    """
    cutoff = parse_time(snapshot.get("captured_at_beijing") or snapshot.get("captured_at"))
    context_path = ROOT / "data" / "state" / "market_structure_context.json"
    context = load_json(context_path) if context_path.exists() else {}
    delta_path = ROOT / "data" / "state" / "research_evidence_delta.json"
    delta = load_json(delta_path) if delta_path.exists() else {}
    context_as_of = parse_time(context.get("as_of_beijing"))
    delta_as_of = parse_time(delta.get("as_of_beijing"))
    context_quality_ready = context.get("status") == "READY" and bool(context.get("items"))
    context_time_valid = bool(cutoff and context_as_of and context_as_of <= cutoff)
    delta_time_valid = bool(cutoff and delta_as_of and delta_as_of <= cutoff)
    by_code = {
        str(item.get('code')): item
        for item in (context.get("items") or [])
        if isinstance(item, dict) and item.get('code')
    }
    delta_by_code = {
        str(item.get('code')): item
        for item in (delta.get("items") or [])
        if isinstance(item, dict) and item.get('code')
    }
    projection_items = []
    for code, name in names.items():
        item = by_code.get(code)
        item_as_of = parse_time(item.get("as_of_beijing")) if item else None
        if not item:
            status = "MISSING"
        elif not context_quality_ready or not context_time_valid or item_as_of is None or item_as_of > cutoff:
            status = "STALE_OR_UNVERIFIABLE"
        else:
            status = "READY"
        historical = item.get("historical_context") if status == "READY" else {}
        turnover = item.get("turnover_acceptance_context") if status == "READY" else {}
        participation = item.get("participation_structure_confirmation") if status == "READY" else {}
        projection_items.append({
            "code": code,
            "name": name,
            "status": status,
            "as_of_beijing": item.get("as_of_beijing") if item else None,
            "source": "data/state/market_structure_context.json" if item else None,
            "historical": {
                "latest_history_date": historical.get("latest_history_date"),
                "return_vs_5_sessions_ago_pct": historical.get("return_vs_5_sessions_ago_pct"),
                "return_vs_20_sessions_ago_pct": historical.get("return_vs_20_sessions_ago_pct"),
                "window_20": historical.get("window_20"),
                "window_60": historical.get("window_60"),
                "historical_zone": historical.get("historical_zone"),
                "trend_state": historical.get("trend_state"),
                "trend_detail": historical.get("trend_detail"),
            },
            "participation": {
                "status": participation.get("status") or turnover.get("status"),
                "completed_bar_date": participation.get("completed_bar_date"),
                "participation_ratio_vs_prior_20d": (
                    participation.get("participation_ratio_vs_prior_20d")
                    if participation.get("participation_ratio_vs_prior_20d") is not None
                    else turnover.get("time_normalized_amount_pace_ratio")
                ),
                "acceptance_behavior": (
                    participation.get("acceptance_behavior")
                    or turnover.get("acceptance_behavior")
                ),
                "enhancement_active": participation.get("enhancement_active"),
            },
            "event_delta": (
                delta_by_code.get(code, {})
                if status == "READY" and delta_time_valid
                else {}
            ),
        })
    statuses = {item["status"] for item in projection_items}
    return {
        "status": "READY" if statuses and statuses == {"READY"} else "PARTIAL_FAIL_SAFE",
        "as_of_beijing": context.get("as_of_beijing"),
        "source": "data/state/market_structure_context.json",
        "pit_cutoff": snapshot.get("captured_at_beijing") or snapshot.get("captured_at"),
        "identity_set": list(names),
        "items": projection_items,
        "consumer_contract": {
            "buy_candidate": {
                "consumer": "existing formal decision and research evidence path",
                "use": "candidate comparison evidence only",
                "can_generate_action_independently": False,
            },
            "held_position_sell": {
                "consumer": "existing formal decision and research evidence path",
                "use": "held-position evidence and opportunity-cost comparison only",
                "can_generate_action_independently": False,
            },
        },
        "decision_boundary": "STATE/PERSISTENCE只提供可审计证据；不得独立生成Trial、Confirm、降低风险、退出、金额或订单动作。缺失、过期、未来或不可验证事实必须显式降级，禁止静默沿用旧状态。",
        "failure_contract": "context或item缺失、context/item超出PIT cutoff、或delta超出PIT cutoff时，保留显式状态并省略不可验证字段。",
    }




def resolve_hypothesis_id(decision: dict, code: str, market_date: str, decision_id: str) -> tuple[str, str]:
    explicit = str(decision.get("hypothesis_id") or "").strip()
    if explicit:
        return explicit, "EXPLICIT"
    lifecycle = str(decision.get("lifecycle") or "")
    if code and "Trial" in lifecycle:
        return f"HYP_{code}_{market_date.replace('-', '')}_{decision_id[-8:]}", "NEW_TRIAL"
    prior_dir = ROOT / "events/decisions"
    if code and prior_dir.exists():
        priors = []
        for path in prior_dir.glob("*.json"):
            try:
                obj = load_json(path)
            except Exception:
                continue
            if str(obj.get("candidate_code") or "") == code and obj.get("hypothesis_id"):
                priors.append(obj)
        if priors:
            priors.sort(key=lambda x: str(x.get("decision_time_beijing") or ""))
            latest = priors[-1]
            if not latest.get("hypothesis_closed"):
                return str(latest["hypothesis_id"]), "CARRY_FORWARD_PRIOR"
            return "", "PRIOR_HYPOTHESIS_CLOSED"
    return "", "UNRESOLVED"


RESEARCH_EVIDENCE_EFFECTS = {
    "ENHANCE",
    "WEAKEN",
    "SUPPORT_HOLD",
    "SUPPORT_NO_ADD",
    "SUPPORT_RELEASE_REVIEW",
    "CONTEXT_ONLY",
}


def validate_research_evidence_used(value: object, object_name: str = "formal_decision.research_evidence_used") -> str:
    """Validate only explicitly supplied ex-ante research usage facts."""
    if value is None:
        return ""
    if not isinstance(value, list):
        return f"{object_name} must be a list"
    if len(value) > 3:
        return f"{object_name} supports at most 3 evidence items"
    for index, item in enumerate(value):
        prefix = f"{object_name}[{index}]"
        if not isinstance(item, dict):
            return f"{prefix} must be an object"
        evidence_id = str(item.get("evidence_id") or "").strip()
        if not evidence_id:
            return f"{prefix}.evidence_id is required"
        effect = str(item.get("decision_effect") or "").strip().upper()
        if effect not in RESEARCH_EVIDENCE_EFFECTS:
            return f"{prefix}.decision_effect is not a registered value"
        if "decisive" in item and not isinstance(item.get("decisive"), bool):
            return f"{prefix}.decisive must be boolean"
        security_code = str(item.get("security_code") or "").strip()
        if security_code and not re.fullmatch(r"\d{6}", security_code):
            return f"{prefix}.security_code must be a 6-digit code"
        evidence_as_of = item.get("evidence_as_of_beijing")
        if evidence_as_of not in (None, "") and parse_time(evidence_as_of) is None:
            return f"{prefix}.evidence_as_of_beijing must be a valid timestamp"
        source = item.get("source")
        if source is not None and not isinstance(source, str):
            return f"{prefix}.source must be text"
    return ""


def record_formal_decision(request: dict) -> tuple[bool, str]:
    decision = request.get("formal_decision")
    if not isinstance(decision, dict) or not decision:
        return False, ""
    decision = dict(decision)
    original_opportunity_status = str(decision.get("opportunity_status") or "").strip()
    canonical_opportunity_status = _canonical_formal_opportunity_status(original_opportunity_status)
    if canonical_opportunity_status and canonical_opportunity_status != original_opportunity_status:
        decision["opportunity_status"] = canonical_opportunity_status
        decision.setdefault("opportunity_status_detail", original_opportunity_status)
    contract_error = validate_formal_decision_contract(decision)
    if contract_error:
        raise ValueError(f"invalid formal decision contract: {contract_error}")
    research_error = validate_research_evidence_used(decision.get("research_evidence_used"))
    if research_error:
        raise ValueError(f"invalid formal decision research-evidence contract: {research_error}")
    account_for_lifecycle = _account_for_decision_validation(request)
    current_path = ROOT / "data/state/CURRENT.json"
    current = load_json(current_path) if current_path.exists() else {}
    market_date = str(request.get("market_date") or current.get("market_date") or "")
    managed_error = validate_managed_position_lifecycle(decision.get("lifecycle"), account_for_lifecycle, "formal_decision.lifecycle")
    if managed_error:
        raise ValueError(f"invalid formal decision managed-position contract: {managed_error}")
    review_error = validate_managed_position_review_contract(
        decision.get("managed_position_reviews"), account_for_lifecycle,
        "formal_decision.managed_position_reviews",
    )
    if review_error:
        raise ValueError(f"invalid formal decision managed-position review contract: {review_error}")
    managed_projection = build_managed_position_projection(ROOT, account_for_lifecycle)
    monitor_path = ROOT / "config/market/etf_monitor_universe.json"
    if monitor_path.exists():
        monitor_universe = load_json(monitor_path)
        monitored_codes = {str(x.get("code") or "") for x in (monitor_universe.get("objects") or [])}
        held_etfs = set(active_account_asset_codes(ROOT, account_for_lifecycle).get("etf", set()))
        current_observations = monitored_codes - held_etfs
    else:
        monitored_codes = set()
        held_etfs = set()
        current_observations = set()
    discovery_inputs = request_bound_discovery_eligibility_inputs(ROOT, market_date, request)
    closure_inputs, closure_error = manual_completion_discovery_inputs(request)
    if closure_error:
        raise ValueError(closure_error)
    if closure_inputs is not None:
        discovery_inputs = closure_inputs
    identity_review_inputs = request_bound_observation_identity_review_inputs(request)
    overlapping_identity = set(discovery_inputs) & set(identity_review_inputs)
    if overlapping_identity:
        raise ValueError("explicit Observation identity review duplicates same-node Discovery input: " + ", ".join(sorted(overlapping_identity)))
    eligibility_inputs = {**discovery_inputs, **identity_review_inputs}
    admitted_discovery, eligibility_error = validate_observation_eligibility_reviews(decision, eligibility_inputs, identity_review_codes=set(identity_review_inputs))
    if eligibility_error:
        raise ValueError(f"invalid formal decision Observation eligibility contract: {eligibility_error}")
    if decision.get("observation_management") not in (None, []) or current_observations or admitted_discovery:
        if not monitor_path.exists():
            raise ValueError("observation management requires canonical ETF monitor universe")
        changes = validate_observation_management(
            decision,
            held_codes=held_etfs,
            monitored_codes=monitored_codes,
            require_existing_coverage=bool(current_observations),
            allowed_admit_codes=admitted_discovery,
        )
        actual_admits = {normalize_code(x.get("code") or "") for x in changes if str(x.get("action") or "").upper() == "ADMIT"}
        if actual_admits != admitted_discovery:
            raise ValueError("formal decision ADMIT actions must exactly match Observation eligibility ADMIT dispositions")
    # Capital-competition coverage belongs to the request-bound Decision Work
    # Package.  ADMIT/REJECT controls Observation identity only; a REJECTed
    # Discovery object was still a legal temporary evaluation object that had to
    # participate in this request's capital competition.
    required_opportunities = request_bound_etf_opportunity_reviews(request)
    if not required_opportunities:
        # Legacy completions predate the Decision Work Package contract.  Keep
        # their historical compatibility path without weakening new production.
        required_opportunities = legal_observation_reviews(decision, current_observations, admitted_discovery)
    capital_error = validate_capital_competition_contract(
        decision.get("capital_competition"), account_for_lifecycle,
        "formal_decision.capital_competition",
        required_etf_opportunities=required_opportunities,
    )
    if capital_error:
        raise ValueError(f"invalid formal decision capital-competition contract: {capital_error}")
    consistency_error = validate_formal_decision_cross_field_consistency(
        decision, account_for_lifecycle, "formal_decision",
    )
    if consistency_error:
        raise ValueError(f"invalid formal decision cross-field consistency: {consistency_error}")
    main_candidate = str(decision.get("main_candidate") or "")
    explicit_code = str(decision.get("candidate_code") or decision.get("code") or "")
    match = re.search(r"（(\d{6})）", main_candidate) or re.search(r"(?<!\d)(\d{6})(?!\d)", main_candidate)
    code = explicit_code or (match.group(1) if match else "")
    name = str(decision.get("candidate_name") or "")
    if not name and code:
        name_match = re.search(rf"([^｜+，,；;]+?)（{re.escape(code)}）", main_candidate)
        if name_match:
            name = name_match.group(1).strip()
    request_id = str(request.get("request_id") or "").strip()
    is_manual_completion = str(request.get("source") or "").strip() == "CHATGPT_MANUAL_FORMAL_COMPLETION"
    parent_request_id = str(request.get("parent_request_id") or "").strip()
    if is_manual_completion and (not parent_request_id or not request_id or parent_request_id == request_id):
        raise ValueError("manual formal completion requires distinct envelope and parent request identities")
    manual_parent_request = _manual_completion_parent_request(request) if is_manual_completion else {}
    if is_manual_completion:
        query_path = ROOT / "data/state/query_context.json"
        if not query_path.exists():
            raise ValueError("manual formal completion requires request-scoped query context")
        query_context = load_json(query_path)
        packet = query_context.get("decision_fact_pack") or {}
        action_readiness = packet.get("formal_action_readiness") or packet.get("formal_reasoning_readiness") or {}
        packet_request_id = str((packet.get("trigger") or {}).get("request_id") or "").strip()
        if packet_request_id not in {parent_request_id, request_id}:
            raise ValueError("manual formal completion query context is not bound to parent/completion request")
        # Action/amount readiness is not a prerequisite for persisting a
        # formally analysed result.  Missing execution precision may limit
        # Trial/Confirm, amount, or sell-share fields, but must not block the
        # already formed Formal Decision completion or force a second run.
        # The decision contract and PIT/source checks below remain mandatory.
    fingerprint_request_id = parent_request_id if is_manual_completion else request_id
    fingerprint = hashlib.sha256(json.dumps({"request_id": fingerprint_request_id, "market_date": market_date, "formal_decision": decision}, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    decision_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(decision.get("decision_id") or request_id or f"{market_date}_{fingerprint[:12]}"))

    # The formal decision cutoff is the task runtime/request time, not the
    # market snapshot capture time. data_as_of_beijing describes the market
    # fact and may precede a same-snapshot Discovery generated before runtime.
    decision_time = str(
        request.get("runtime_now")
        or request.get("requested_at_beijing")
        or decision.get("runtime_now")
        or ""
    ).strip()
    if not decision_time:
        decision_time = datetime.now(SHANGHAI).isoformat(timespec="seconds")
    availability_time = str(
        request.get("persistence_available_at_beijing")
        or request.get("decision_persisted_at_beijing")
        or decision.get("issued_at_beijing")
        or decision.get("decision_effective_at_beijing")
        or request.get("requested_at_beijing")
        or ""
    )
    consumed_snapshot = str(
        request.get("consumed_snapshot")
        or request.get("consumed_snapshot_path")
        or decision.get("consumed_snapshot")
        or decision.get("consumed_snapshot_path")
        or ""
    )
    external_evidence = None
    request_type = str(request.get("request_type") or "").upper()
    external_path = str(request.get("consumed_external_market_evidence") or "").strip()
    if request_type == "EMERGENCY_EXTERNAL_MARKET_EVIDENCE":
        if consumed_snapshot:
            raise ValueError("external evidence and consumed_snapshot are mutually exclusive")
        external_evidence = validate_external_market_evidence(
            request, ROOT, decision_time=decision_time,
            availability_time=availability_time,
            ingress_path=str(request.get("_ingress_path") or ""),
        )
        snapshot_rel = external_evidence["path"]
        snapshot = {
            "market_date": external_evidence["market_date"],
            "captured_at_beijing": external_evidence["retrieved_at_beijing"],
            "quality_status": "PASS",
            "rows": external_evidence["rows"],
        }
        pit_status = "EXTERNAL_MARKET_EVIDENCE_VALIDATED"
    elif external_path:
        raise ValueError("external evidence path requires EMERGENCY_EXTERNAL_MARKET_EVIDENCE request_type")
    else:
        snapshot_rel, snapshot, pit_status = select_point_in_time_snapshot(
            market_date, decision_time, availability_time=availability_time, consumed_snapshot=consumed_snapshot
        )
    if is_manual_completion and (
        not snapshot_rel
        or pit_status not in {
            "CONSUMED_SNAPSHOT_VALIDATED",
            "POINT_IN_TIME_SNAPSHOT_TWO_CLOCK_VALIDATED",
            "EXTERNAL_MARKET_EVIDENCE_VALIDATED",
        }
    ):
        raise ValueError(f"manual formal decision requires legal PIT/source snapshot: {pit_status}")
    request_bound_query_time_pit = False
    if is_manual_completion and not external_evidence and not _manual_completion_snapshot_is_post_request(
        manual_parent_request, snapshot
    ):
        request_bound_query_time_pit = (
            _manual_completion_envelope_pit_ready(request, manual_parent_request, parent_request_id)
            or _manual_completion_request_bound_pit_ready(query_context, parent_request_id)
        )
        if not request_bound_query_time_pit:
            raise ValueError(
                "manual formal decision requires a qualified post-request snapshot "
                "or a READY request-bound query-time PIT closure"
            )
        pit_status = "REQUEST_BOUND_QUERY_TIME_PIT_WITH_PRIOR_CANONICAL_SNAPSHOT"

    supplied_price = safe_float(decision.get("price_at_decision"))
    supplied_as_of = str(decision.get("price_as_of_beijing") or "")
    supplied_time = parse_time(supplied_as_of)
    cutoff = parse_time(decision_time)
    supplied_point_in_time = supplied_price is not None and supplied_time is not None and cutoff is not None and supplied_time <= cutoff
    price_at_decision = supplied_price if supplied_point_in_time else None
    price_as_of = supplied_as_of if supplied_point_in_time else ""
    price_source = "FORMAL_DECISION_SUPPLIED_POINT_IN_TIME" if supplied_point_in_time else ""
    if price_at_decision is None and code and snapshot:
        row = next((x for x in (snapshot.get("rows") or []) if str(x.get("symbol")) == code and x.get("quality_status") == "PASS"), None)
        if row:
            price_at_decision = row.get("close")
            price_as_of = str(row.get("as_of_beijing") or "")
            price_source = "POINT_IN_TIME_SNAPSHOT"
    if external_evidence:
        evidence_row = next(
            (x for x in external_evidence["rows"]
             if str(x.get("symbol") or "").split(".")[0] == code.split(".")[0]),
            None,
        )
        if evidence_row is None:
            raise ValueError("external evidence does not contain formal decision candidate")
        evidence_price = safe_float(evidence_row.get("close"))
        evidence_as_of = str(evidence_row.get("provider_as_of_beijing") or "")
        if supplied_price is not None and (evidence_price is None or abs(supplied_price - evidence_price) > 1e-12):
            raise ValueError("supplied price does not match external evidence")
        if supplied_as_of and supplied_as_of != evidence_as_of:
            raise ValueError("supplied price time does not match external evidence")
        price_at_decision = evidence_price
        price_as_of = evidence_as_of
        price_source = "EMERGENCY_EXTERNAL_MARKET_EVIDENCE"
    elif supplied_price is not None and not supplied_point_in_time and not price_source:
        pit_status = "SUPPLIED_PRICE_REJECTED_NO_VERIFIABLE_POINT_IN_TIME"

    hypothesis_id, hypothesis_link_status = resolve_hypothesis_id(decision, code, market_date, decision_id)
    lifecycle = str(decision.get("lifecycle") or "")
    hypothesis_closed = "退出" in lifecycle or str(decision.get("hypothesis_status") or "").upper() == "CLOSED"
    comparison = build_comparison_snapshot(snapshot) if snapshot else {"items": [], "interpretation_rule": "决策时点无可用历史快照，不使用未来数据补齐。"}
    event = {"event_type": "FORMAL_DECISION", "decision_id": decision_id, "request_id": request_id, "parent_request_id": parent_request_id or None, "fingerprint": fingerprint, "market_date": market_date, "decision_time_beijing": decision_time, "decision_effective_at_beijing": str(decision.get("decision_effective_at_beijing") or decision.get("issued_at_beijing") or ""), "decision_effective_ordering": str(decision.get("decision_effective_ordering") or ""), "timing_quality": str(decision.get("timing_quality") or ""), "timing_provenance": str(decision.get("timing_provenance") or ""), "interaction_scenario": request.get("interaction_scenario"), "candidate_code": code, "candidate_name": name, "hypothesis_id": hypothesis_id, "hypothesis_link_status": hypothesis_link_status, "hypothesis_closed": hypothesis_closed, "price_at_decision": price_at_decision, "price_as_of_beijing": price_as_of, "price_source_snapshot": snapshot_rel, "price_source": price_source, "point_in_time_status": pit_status, "comparison_snapshot": comparison, "formal_decision": decision, "managed_position_sell_review": managed_projection, "read_only_research_event": True, "decision_boundary": "只保存ChatGPT已经形成的正式决策和决策时点可见证据。禁止使用决策时点之后的行情回填价格或比较快照；研究留痕用于验证候选选择、假设生命周期、判断与执行质量，不自行推导交易权限。", "market_evidence_type": "EMERGENCY_EXTERNAL_MARKET_EVIDENCE" if external_evidence else "CANONICAL_SNAPSHOT", "external_evidence_path": external_evidence["path"] if external_evidence else "", "external_evidence_id": external_evidence["evidence_id"] if external_evidence else "", "external_evidence_validation": external_evidence["validation_status"] if external_evidence else "",
        "request_bound_query_time_pit": request_bound_query_time_pit,
        "request_bound_query_time_pit_source": (
            "completion_envelope.request_bound_pit_closure"
            if request_bound_query_time_pit and _manual_completion_envelope_pit_ready(request, manual_parent_request, parent_request_id)
            else ("data/state/query_context.json" if request_bound_query_time_pit else "")
        ),
        "external_evidence_scope": external_evidence.get("evidence_scope", "") if external_evidence else "",
        "decision_evidence_eligibility": external_evidence.get("decision_evidence_eligibility", "") if external_evidence else "",
        "execution_price_eligibility": external_evidence.get("execution_price_eligibility", "") if external_evidence else "",
        "execution_revalidation_required": bool(external_evidence.get("execution_revalidation_required")) if external_evidence else False,
        "standalone_action_allowed": external_evidence.get("standalone_action_allowed") if external_evidence else None,
        "execution_boundary": (
            "人工执行前必须刷新当前最新行情并重新确认；条件失效时不得执行原计划"
            if external_evidence and external_evidence.get("execution_price_eligibility") != "EXECUTION_PRICE_ELIGIBLE"
            else ""
        ),
        "source_type": request.get("request_type") if str(request.get("request_type") or "").upper() == BUSINESS_DECISION_SOURCE else "", "source_fingerprint": request.get("_source_fingerprint") or "", "reply_ready": bool(request.get("_source_fingerprint")), "presentation_binding": _formal_decision_presentation_binding(request, request_id, decision_id), "recorded_at_beijing": datetime.now(SHANGHAI).isoformat(timespec="seconds")}
    # New production Formal Decision delivery must never use the historical
    # events/decisions writer. Its only canonical publication is the separate
    # completion ingress, which writes events/reviews/formal_<occurrence_id>.json.
    if str(request.get("request_type") or "").strip().upper() == BUSINESS_DECISION_SOURCE:
        raise ValueError(
            "new Formal Decision production source cannot use legacy events/decisions writer"
        )
    if (
        str(request.get("request_type") or "").strip().upper() == "SCHEDULED_REVIEW_COMPLETION"
        and str(request.get("source") or "").strip().upper() == "CHATGPT_SCHEDULED_REVIEW_COMPLETION_OWNER"
        and str(request.get("formal_fact_type") or "").strip().upper() in {
            "FORMAL_POST_CLOSE_REVIEW",
            "FORMAL_CURRENT_MAIN_DECISION",
        }
        and str(request.get("task_id") or "").strip() == "ETF正式决策"
    ):
        raise ValueError(
            "Formal Decision completion must use events/reviews/formal_<occurrence_id>.json owner"
        )
    event_path = ROOT / "events/decisions" / f"{decision_id}.json"
    event_path.parent.mkdir(parents=True, exist_ok=True)
    if event_path.exists():
        prior = load_json(event_path)
        if str(request.get("request_type") or "").upper() == BUSINESS_DECISION_SOURCE:
            prior_source = str(prior.get("source_fingerprint") or "").strip()
            current_source = str(request.get("_source_fingerprint") or "").strip()
            if prior_source and current_source and prior_source != current_source:
                raise ValueError("business decision source semantic conflict: immutable source fingerprint mismatch")
        if is_manual_completion and prior.get("fingerprint") == fingerprint:
            if (
                prior.get("price_source_snapshot") == snapshot_rel
                and prior.get("point_in_time_status") == pit_status
            ):
                return True, decision_id
            raise ValueError("manual formal decision retry changed its PIT/source snapshot linkage")
        if is_manual_completion:
            raise ValueError("manual formal decision_id is already bound to a different request or decision")
        if prior.get("fingerprint") == fingerprint and prior.get("price_source_snapshot") == snapshot_rel:
            # Preserve semantic idempotency while refreshing the non-semantic
            # user-visible presentation binding when a replay supplies newer
            # presentation text for the same immutable decision fact.
            if prior.get("presentation_binding") != event.get("presentation_binding"):
                prior["presentation_binding"] = event.get("presentation_binding")
                atomic_json_write(event_path, prior)
            return True, decision_id
    atomic_json_write(event_path, event)
    return True, decision_id


def _formal_decision_presentation_binding(request: dict, request_id: str, decision_id: str) -> dict:
    """Validate and fingerprint supplied Formal Decision user-facing text."""
    supplied = request.get("presentation_content")
    if supplied in (None, ""):
        return {"status": "NOT_SUPPLIED", "presentation_valid": False, "business_reply_eligible": bool(request.get("_source_fingerprint"))}
    return build_formal_decision_presentation_binding(
        str(supplied),
        request_id=request_id,
        decision_id=decision_id,
        parent_request_id=str(request.get("parent_request_id") or request_id),
        report_id=f"etf-formal-decision:{decision_id}",
        canonical_closure_confirmed=bool(request.get("canonical_closure_confirmed")),
        technical_audit_mode=bool(request.get("technical_audit_mode")),
    )


def validate_formal_decision_contract(decision: dict) -> str:
    """Validate stable user-facing decision enums before persistence.

    Formal facts are validated at their canonical ingress, rather than repaired
    later by notification rendering.  This intentionally validates only the
    existing contract fields and does not infer a transaction or alter MASTER.
    """
    opportunity_status = _canonical_formal_opportunity_status(decision.get("opportunity_status"))
    if not opportunity_status:
        return "opportunity_status must be one of: " + ", ".join(sorted(FORMAL_OPPORTUNITY_STATUSES))
    risk = decision.get("risk_permission")
    if risk is not None and str(risk).strip() not in {"禁止新增", "允许Trial", "允许Confirm"}:
        return "risk_permission is not a registered formal value"
    lifecycle_error = _validate_formal_lifecycle(decision.get("lifecycle"))
    if lifecycle_error:
        return lifecycle_error
    lifecycle_error = validate_current_lifecycle_contract(decision.get("lifecycle"), _load_account_for_lifecycle_validation())
    if lifecycle_error:
        return lifecycle_error
    return ""


def _canonical_formal_opportunity_status(value: object) -> str:
    """Map unambiguous rich status text to the existing canonical enum."""
    text = str(value or "").strip()
    if text in FORMAL_OPPORTUNITY_STATUSES:
        return text
    for prefix, canonical in (
        ("Trial", "Trial机会"),
        ("Confirm", "Confirm机会"),
        ("观察", "观察机会"),
        ("无机会", "无机会"),
    ):
        if text.startswith(prefix):
            return canonical
    return ""


def _validate_formal_lifecycle(value: object, object_name: str = "lifecycle") -> str:
    """Validate lifecycle actions without narrowing the existing multi-object schema.

    Current formal decisions use both a single legacy string and a mapping from
    security name to per-object lifecycle text.  The canonical contract is the
    action expressed for each object; explanatory text may accompany that
    action and is retained for compatibility.
    """
    if value is None or value == "":
        return ""
    if isinstance(value, dict):
        for security, action in value.items():
            if not str(security).strip():
                return f"{object_name} contains an empty object key"
            error = _validate_formal_lifecycle(action, f"{object_name}[{security}]")
            if error:
                return error
        return ""
    if not isinstance(value, str):
        return f"{object_name} must be text or an object-to-lifecycle mapping"
    text = value.strip()
    if not text:
        return ""
    clauses = [part.strip() for part in text.replace(";", "；").split("；") if part.strip()]
    current_seen = False
    for clause in clauses:
        # Historical Trial/Confirm/exit wording is explanatory only.  It may
        # follow a current action, but it cannot be the current action itself.
        historical_exit = "已退出" in clause
        if "持有并" in clause or "持有且" in clause:
            return f"{object_name} clause must state the current holding action explicitly: {clause}"
        current_actions = ("持有管理", "持仓管理", "降低风险", "退出")
        has_current_action = any(
            action in clause and not (action == "退出" and historical_exit)
            for action in current_actions
        )
        legacy_hold = "持有" in clause and not has_current_action and "持有并" not in clause and "持有且" not in clause
        if not has_current_action and current_seen and (historical_exit or any(term in clause for term in ("Trial", "Confirm", "观察", "已关闭", "继续"))):
            continue
        if not has_current_action and not legacy_hold:
            return f"{object_name} clause has no registered lifecycle action: {clause}"
        current_seen = True
    return ""


def _load_account_for_lifecycle_validation() -> dict:
    """Load the canonical account fact for current lifecycle validation."""
    account_path = ROOT / "data" / "state" / "account_fact.json"
    return load_json(account_path) if account_path.exists() else {}


def _account_for_decision_validation(request: dict) -> dict:
    """Resolve the account fact at the decision boundary being validated.

    Historical Formal Decision recovery validates the immutable decision against
    the account snapshot captured in its request-bound query context. Ordinary
    current completion keeps the existing current-account contract. The
    snapshot is request-local only and is never persisted or used to rewrite
    current account state.
    """
    if request.get("_historical_replay") is True:
        historical = request.get("_historical_account_fact")
        if not isinstance(historical, dict) or not historical:
            raise ValueError("historical Formal Decision recovery requires request-bound account fact")
        return json.loads(json.dumps(historical))
    return _load_account_for_lifecycle_validation()


def _lifecycle_object_code(security: object) -> str:
    match = re.search(r"(?<!\d)(\d{6})(?!\d)", str(security or ""))
    return normalize_code(match.group(1)) if match else ""


def _is_historical_lifecycle_explanation(text: str) -> bool:
    return any(marker in text for marker in ("历史", "曾", "来源", "解释", "原", "previous", "historical"))


def _managed_position_code(key: object, managed: list[dict]) -> str:
    text = str(key or "")
    for item in managed:
        if item["code"] in text or item["name"] in text:
            return item["code"]
    return ""


def validate_managed_position_lifecycle(value: object, account: dict, object_name: str = "lifecycle") -> str:
    """Require one explicit lifecycle line/entry for every positive account position."""
    managed = build_managed_position_projection(ROOT, account or {}).get("positions", [])
    if not managed:
        return ""
    covered: set[str] = set()
    if isinstance(value, dict):
        for key in value:
            code = _managed_position_code(key, managed)
            if code:
                covered.add(code)
    elif isinstance(value, str):
        lines = [line.strip() for line in value.splitlines() if line.strip()]
        for line in lines:
            matches = [item["code"] for item in managed if item["code"] in line]
            if len(matches) == 1:
                covered.add(matches[0])
            elif len(matches) > 1:
                return f"{object_name} must provide one separate line per managed position"
    missing = [f"{item['name']}（{item['code']}）" for item in managed if item["code"] not in covered]
    if missing:
        return f"{object_name} is missing current managed positions: {', '.join(missing)}"
    return ""


def discovery_eligibility_inputs(root: Path, market_date: str = "", context: dict | None = None) -> dict[str, dict]:
    if context is None:
        path = root / "data" / "state" / "query_context.json"
        if not path.exists():
            return {}
        context = load_json(path)
    if not isinstance(context, dict):
        return {}
    context_market_date = str(context.get("market_date") or (context.get("current") or {}).get("market_date") or "")
    if market_date and context_market_date != str(market_date):
        return {}
    discovery = context.get("formal_etf_discovery") or context.get("opportunity_inputs") or (context.get("decision_fact_pack") or {}).get("opportunity_inputs") or {}
    return {
        normalize_code(item.get('code') or ""): item
        for item in (formal_discovery_candidates(discovery) or [])
        if isinstance(item, dict) and normalize_code(item.get('code') or "")
    }


def request_bound_discovery_eligibility_inputs(root: Path, market_date: str, request: dict) -> dict[str, dict]:
    if request.get("_historical_replay") is not True:
        return discovery_eligibility_inputs(root, market_date)

    context = request.get("_historical_query_context")
    if not isinstance(context, dict) or not context:
        raise ValueError("historical Formal Decision replay requires request-bound Discovery context")
    inputs = discovery_eligibility_inputs(root, market_date, context=context)
    dwp = request.get("decision_work_package") or {}
    problem_graph = dwp.get("problem_graph") if isinstance(dwp, dict) else None
    if not isinstance(problem_graph, list):
        raise ValueError("historical Formal Decision replay requires request-bound DWP problem_graph")

    graph_codes = []
    for item in problem_graph:
        if not isinstance(item, dict):
            raise ValueError("historical Formal Decision replay DWP problem_graph contains an invalid item")
        problem_id = str(item.get("problem_id") or "")
        if not problem_id.startswith("DISCOVERY:"):
            continue
        code = normalize_code(problem_id.split(":", 1)[1])
        if not code:
            raise ValueError("historical Formal Decision replay DWP Discovery item has no code")
        graph_codes.append(code)
    if len(graph_codes) != len(set(graph_codes)) or set(inputs) != set(graph_codes):
        raise ValueError("historical Formal Decision Discovery candidates do not match request-bound DWP")
    return inputs


def manual_completion_discovery_inputs(request: dict) -> tuple[dict[str, dict] | None, str]:
    """Recover immutable same-request Discovery eligibility after query_context moves on."""
    if str(request.get("source") or "").upper() != "CHATGPT_MANUAL_FORMAL_COMPLETION":
        return None, ""
    closure = request.get("observation_eligibility_closure")
    if closure is None:
        return None, ""
    if not isinstance(closure, dict):
        return None, "manual completion observation_eligibility_closure must be an object"
    parent_id = str(request.get("parent_request_id") or "").strip()
    if (
        str(closure.get("parent_request_id") or "").strip() != parent_id
        or str(closure.get("status") or "").upper() != "READY"
    ):
        return None, "manual completion observation eligibility closure is not bound READY to parent request"
    candidates = closure.get("candidates")
    if not isinstance(candidates, list):
        return None, "manual completion observation eligibility closure requires candidates"
    out: dict[str, dict] = {}
    for index, item in enumerate(candidates):
        if not isinstance(item, dict):
            return None, f"manual completion observation eligibility closure candidate[{index}] must be an object"
        code = normalize_code(item.get('code') or "")
        quote_status = str(item.get("formal_quote_status") or "").upper()
        if not code or code in out:
            return None, f"manual completion observation eligibility closure candidate[{index}] has invalid or duplicate code"
        if quote_status not in {"READY", "DEGRADED", "FAILED"}:
            return None, f"manual completion observation eligibility closure candidate[{index}] has invalid formal_quote_status"
        out[code] = {"code": code, "formal_quote_status": quote_status}
    return out, ""


def validate_observation_eligibility_reviews(decision: dict, inputs: dict[str, dict], *, identity_review_codes: set[str] | None = None) -> tuple[set[str], str]:
    if not inputs:
        return set(), ""
    reviews = decision.get("observation_eligibility_reviews")
    if not isinstance(reviews, list):
        return set(), "formal_decision.observation_eligibility_reviews must cover every same-node Discovery input"
    seen, admitted = set(), set()
    identity_review_codes = {normalize_code(code) for code in (identity_review_codes or set())}
    for index, review in enumerate(reviews):
        if not isinstance(review, dict):
            return set(), f"formal_decision.observation_eligibility_reviews[{index}] must be an object"
        code = normalize_code(review.get("code") or review.get("security_code") or "")
        disposition = str(review.get("disposition") or "").upper().strip()
        if code not in inputs or code in seen:
            return set(), f"formal_decision.observation_eligibility_reviews[{index}] has unknown or duplicate code"
        if disposition not in {"ADMIT", "REJECT"}:
            return set(), f"formal_decision.observation_eligibility_reviews[{index}].disposition must be ADMIT or REJECT"
        if not str(review.get("reason") or "").strip():
            return set(), f"formal_decision.observation_eligibility_reviews[{index}] requires reason"
        if disposition == "ADMIT":
            quote_status = str(inputs[code].get("formal_quote_status") or "").upper()
            # MASTER 3.2: a persistent Observation identity may be admitted on lawful
            # non-execution cross-node evidence even when the current executable quote
            # is unavailable.  Discovery-origin admission still requires READY because
            # it originates in same-node opportunity qualification.
            if code not in identity_review_codes and quote_status != "READY":
                return set(), f"formal_decision cannot ADMIT Discovery input {code} without READY formal quote"
            admitted.add(code)
        seen.add(code)
    missing = sorted(set(inputs) - seen)
    if missing:
        return set(), "formal_decision.observation_eligibility_reviews missing Discovery inputs: " + ", ".join(missing)
    return admitted, ""


def legal_observation_reviews(decision: dict, current_observations: set[str], admitted: set[str]) -> dict[str, str]:
    actions = {
        normalize_code(item.get('code') or ""): str(item.get("action") or "").upper()
        for item in (decision.get("observation_management") or [])
        if isinstance(item, dict)
    }
    legal = {code for code in current_observations if actions.get(code) == "RETAIN"} | set(admitted)
    return {code: "OBSERVED_ETF" for code in legal}


def request_bound_observation_identity_review_inputs(request: dict) -> dict[str, dict]:
    """Return explicit non-managed Observation identity reviews frozen in the request-bound DWP."""
    work_package = request.get("decision_work_package") or {}
    graph = work_package.get("problem_graph") if isinstance(work_package, dict) else None
    if not isinstance(graph, list):
        return {}
    out: dict[str, dict] = {}
    for item in graph:
        if not isinstance(item, dict):
            continue
        problem_id = str(item.get("problem_id") or "")
        if not problem_id.startswith("OBSERVATION_REVIEW:"):
            continue
        code = normalize_code(problem_id.split(":", 1)[1])
        if not code or code in out:
            raise ValueError("decision work package has invalid or duplicate explicit Observation identity review")
        if str(item.get("role_contract") or "") != "EXPLICIT_OBSERVATION_IDENTITY_REVIEW_V1":
            raise ValueError("explicit Observation identity review has invalid role contract")
        out[code] = {
            "code": code,
            "formal_quote_status": str(item.get("formal_quote_status") or "").upper(),
            "source": "REQUEST_BOUND_EXPLICIT_OBSERVATION_IDENTITY_REVIEW",
        }
    return out


def request_bound_etf_opportunity_reviews(request: dict) -> dict[str, str]:
    """Return the immutable ETF opportunity domain frozen in this Formal Decision request.

    A durable BUSINESS_DECISION_SOURCE carries the same request-bound Decision Work
    Package that ChatGPT answered.  Persistence must validate coverage against that
    frozen problem graph, not reconstruct the decision-object universe from a later
    monitor/query state.  Observation eligibility remains a separate identity gate.
    """
    work_package = request.get("decision_work_package") or {}
    graph = work_package.get("problem_graph") if isinstance(work_package, dict) else None
    if not isinstance(graph, list):
        return {}
    required: dict[str, str] = {}
    seen_roles: dict[str, set[str]] = {}
    for item in graph:
        if not isinstance(item, dict):
            continue
        problem_id = str(item.get("problem_id") or "")
        if problem_id.startswith("OBSERVATION:"):
            code = normalize_code(problem_id.split(":", 1)[1])
            category = "OBSERVED_ETF"
        elif problem_id.startswith(("DISCOVERY:", "OBSERVATION_REVIEW:")):
            code = normalize_code(problem_id.split(":", 1)[1])
            category = "OBSERVATION_EVALUATION_INPUT"
        else:
            continue
        if not code:
            raise ValueError("decision work package has invalid ETF opportunity identity")
        prior_roles = seen_roles.get(code, set())
        if category in prior_roles:
            raise ValueError("decision work package has invalid or duplicate ETF opportunity identity")
        if code in required:
            role_pair = prior_roles | {category}
            if role_pair != {"OBSERVED_ETF", "OBSERVATION_EVALUATION_INPUT"}:
                raise ValueError("decision work package has invalid or duplicate ETF opportunity identity")
            # One instrument may have two distinct decision roles in the same
            # node: an existing Observation and a temporary Discovery evaluation.
            # Capital competition is instrument-level, so the registered
            # Observation identity owns the single canonical opportunity row.
            required[code] = "OBSERVED_ETF"
            seen_roles[code] = role_pair
            continue
        required[code] = category
        seen_roles[code] = {category}
    return required


def freeze_source_work_package(source_payload: dict, decision_work_package: dict) -> dict:
    """Bind the exact request-bound DWP to the in-memory Source projection."""
    if not isinstance(source_payload, dict) or not isinstance(decision_work_package, dict):
        raise ValueError("source payload and decision work package must be objects")
    graph = decision_work_package.get("problem_graph")
    if not isinstance(graph, list) or not graph:
        raise ValueError("source projection requires a non-empty request-bound problem graph")
    bound = json.loads(json.dumps(source_payload))
    bound["decision_work_package"] = json.loads(json.dumps(decision_work_package))
    return bound


def required_etf_opportunity_reviews(root: Path, account: dict, market_date: str = "") -> dict[str, str]:
    """Return the request-node ETF opportunity set that formal completion must cover.

    Current query_context must never be projected backwards onto a historical
    replay.  Coverage is enforced only when the decision market_date matches
    the query-context market_date that enumerated the node.
    """
    path = root / "data" / "state" / "query_context.json"
    if not path.exists():
        return {}
    context = load_json(path)
    context_market_date = str(context.get("market_date") or (context.get("current") or {}).get("market_date") or "")
    if market_date and context_market_date != str(market_date):
        return {}
    decision_context = context.get("decision_context") if isinstance(context.get("decision_context"), dict) else context
    capital = (decision_context or {}).get("capital_efficiency_ranking") or context.get("capital_efficiency_ranking") or {}
    rows = capital.get("comparison_universe") or capital.get("ordered_candidates") or []
    required: dict[str, str] = {}
    for item in rows:
        if not isinstance(item, dict):
            continue
        category = str(item.get("category") or "").upper()
        if category not in {"OBSERVED_ETF", "OBSERVATION_EVALUATION_INPUT"}:
            continue
        code = normalize_code(item.get('code') or "")
        if code:
            required[code] = category
    return required


def validate_capital_competition_contract(value: object, account: dict, object_name: str = "capital_competition", required_etf_opportunities: dict[str, str] | None = None) -> str:
    """Validate whole-account capital-allocation completion without making the decision."""
    if not isinstance(value, dict):
        return f"{object_name} must be an object"
    required = (
        "next_unit_capital_use",
        "full_competition_completed",
        "releasable_capital_reviewed",
        "post_action_deployable_cash",
        "future_opportunity_capacity",
        "cash_opportunity_cost",
        "alternative_capital_use_review",
        "concentration_account_structure_effect",
        "selected_state_reason",
        "new_amount_yuan",
    )
    missing = [key for key in required if key not in value or value[key] in (None, "", [])]
    if missing:
        return f"{object_name} missing required fields: {', '.join(missing)}"
    if value.get("full_competition_completed") is not True:
        return f"{object_name}.full_competition_completed must be true"
    if not isinstance(value.get("releasable_capital_reviewed"), bool):
        return f"{object_name}.releasable_capital_reviewed must be boolean"

    new_amount = safe_float(value.get("new_amount_yuan"))
    post_cash = safe_float(value.get("post_action_deployable_cash"))
    if new_amount is None or new_amount < 0:
        return f"{object_name}.new_amount_yuan must be a non-negative number"
    if post_cash is None or post_cash < 0:
        return f"{object_name}.post_action_deployable_cash must be a non-negative number"
    if new_amount == 0 and not str(value.get("zero_amount_decisive_reason") or "").strip():
        return f"{object_name} requires zero_amount_decisive_reason when new_amount_yuan is 0"

    states = value.get("compared_capital_states")
    if not isinstance(states, list) or len(states) < 2:
        return f"{object_name}.compared_capital_states must contain at least two executable states"
    for index, state in enumerate(states):
        if not isinstance(state, dict):
            return f"{object_name}.compared_capital_states[{index}] must be an object"
        for key in ("state_name", "capital_action", "remaining_deployable_cash", "why_not_selected", "opportunity_cost_if_selected"):
            if key not in state or state[key] in (None, ""):
                return f"{object_name}.compared_capital_states[{index}] missing {key}"
        if safe_float(state.get("remaining_deployable_cash")) is None:
            return f"{object_name}.compared_capital_states[{index}].remaining_deployable_cash must be numeric"

    membership = active_account_asset_codes(ROOT, account or {})
    held_etfs = set(membership.get("etf") or set())
    add_reviews = value.get("held_etf_add_capital_reviews")
    if held_etfs:
        if not isinstance(add_reviews, list):
            return f"{object_name}.held_etf_add_capital_reviews must cover current held ETFs"
        covered = set()
        for index, review in enumerate(add_reviews):
            if not isinstance(review, dict):
                return f"{object_name}.held_etf_add_capital_reviews[{index}] must be an object"
            code = normalize_code(review.get("security_code") or review.get("code") or "")
            if code not in held_etfs:
                return f"{object_name}.held_etf_add_capital_reviews[{index}] has unknown held ETF"
            if code in covered:
                return f"{object_name}.held_etf_add_capital_reviews must cover each held ETF exactly once"
            covered.add(code)
            for key in ("eligible_for_additional_capital_review", "conclusion", "reason"):
                if key not in review or review[key] in (None, ""):
                    return f"{object_name}.held_etf_add_capital_reviews[{index}] missing {key}"
            if not isinstance(review.get("eligible_for_additional_capital_review"), bool):
                return f"{object_name}.held_etf_add_capital_reviews[{index}].eligible_for_additional_capital_review must be boolean"
        missing_held = sorted(held_etfs - covered)
        if missing_held:
            return f"{object_name}.held_etf_add_capital_reviews missing held ETFs: {', '.join(missing_held)}"

    required_etf_opportunities = required_etf_opportunities or {}
    reviews = value.get("etf_opportunity_reviews")
    if required_etf_opportunities:
        if not isinstance(reviews, list):
            return f"{object_name}.etf_opportunity_reviews must cover all current observation and discovered ETFs"
        covered: set[str] = set()
        for index, review in enumerate(reviews):
            if not isinstance(review, dict):
                return f"{object_name}.etf_opportunity_reviews[{index}] must be an object"
            code = normalize_code(review.get("security_code") or review.get("code") or "")
            if code not in required_etf_opportunities:
                return f"{object_name}.etf_opportunity_reviews[{index}] has unknown ETF opportunity object"
            if code in covered:
                return f"{object_name}.etf_opportunity_reviews must cover each ETF opportunity exactly once"
            covered.add(code)
            category = str(review.get("category") or "").upper()
            if category != required_etf_opportunities[code]:
                return f"{object_name}.etf_opportunity_reviews[{index}].category conflicts with query context"
            for key in ("opportunity_status", "conclusion", "reason"):
                if key not in review or review[key] in (None, ""):
                    return f"{object_name}.etf_opportunity_reviews[{index}] missing {key}"
            if str(review.get("opportunity_status") or "").strip() not in FORMAL_OPPORTUNITY_STATUSES:
                return f"{object_name}.etf_opportunity_reviews[{index}].opportunity_status is not a registered formal value"
        missing = sorted(set(required_etf_opportunities) - covered)
        if missing:
            return f"{object_name}.etf_opportunity_reviews missing ETF opportunities: {', '.join(missing)}"
    elif reviews not in (None, []):
        return f"{object_name}.etf_opportunity_reviews supplied but current query context has no observation/discovered ETF requirement"

    migrations = value.get("capital_release_migrations")
    if migrations is not None:
        if not isinstance(migrations, list):
            return f"{object_name}.capital_release_migrations must be a list"
        for index, migration in enumerate(migrations):
            if not isinstance(migration, dict):
                return f"{object_name}.capital_release_migrations[{index}] must be an object"
            for key in ("source", "amount_or_quantity", "destination", "reason"):
                if key not in migration or migration[key] in (None, ""):
                    return f"{object_name}.capital_release_migrations[{index}] missing {key}"
    return ""


def validate_formal_decision_cross_field_consistency(
    decision: object, account: dict, object_name: str = "formal_decision"
) -> str:
    """Reject deterministic contradictions across already-required formal-decision fields.

    This validator never chooses an action. It only checks whether decision-supplied
    capital and per-position conclusions can all be true at the same time.
    """
    if not isinstance(decision, dict):
        return f"{object_name} must be an object"
    capital = decision.get("capital_competition")
    reviews = decision.get("managed_position_reviews")
    if not isinstance(capital, dict):
        return ""
    if reviews is None:
        reviews = []
    if not isinstance(reviews, list):
        return ""

    review_by_code = {}
    for review in reviews:
        if not isinstance(review, dict):
            continue
        code = normalize_code(review.get("security_code") or review.get("code") or "")
        if code:
            review_by_code[code] = review

    migrations = capital.get("capital_release_migrations") or []
    if isinstance(migrations, list) and migrations and capital.get("releasable_capital_reviewed") is not True:
        return f"{object_name}.capital_competition has release migrations but releasable_capital_reviewed is not true"

    account_positions = {}
    for position in (account or {}).get("positions") or []:
        if not isinstance(position, dict):
            continue
        code = normalize_code(first(position, "code", "symbol", "security_code", "instrument_code"))
        if code:
            account_positions[code] = position

    migration_sources = set()
    if isinstance(migrations, list):
        for index, migration in enumerate(migrations):
            if not isinstance(migration, dict):
                continue
            source_text = str(migration.get("source") or "")
            matches = [
                code for code in account_positions
                if code and (code in source_text or str(first(account_positions[code], "name", "security_name") or "") in source_text)
            ]
            if len(matches) == 1:
                migration_sources.add(matches[0])
            elif len(matches) == 0:
                normalized = normalize_code(source_text)
                if normalized:
                    return f"{object_name}.capital_competition.capital_release_migrations[{index}] source is not a current account asset"

    for code in migration_sources:
        review = review_by_code.get(code)
        if review and str(review.get("current_action") or "").strip() in {"持有", "HOLD"}:
            return f"{object_name}.managed_position_reviews[{code}] cannot HOLD while the same asset funds a capital release migration"

    new_amount = safe_float(capital.get("new_amount_yuan"))
    if new_amount == 0:
        zero_reason = " ".join(str(capital.get("zero_amount_decisive_reason") or "").split())
        risk_only_reasons = {
            "风险许可禁止新增",
            "风险许可为禁止新增",
            "风险许可不允许新增",
            "风险率过低",
            "风险较高禁止新增",
        }
        if zero_reason in risk_only_reasons:
            return (
                f"{object_name}.zero_amount_decisive_reason cannot use risk permission alone; "
                "must reflect completed capital competition"
            )
    states = capital.get("compared_capital_states") or []
    selected = [
        state for state in states
        if isinstance(state, dict) and str(state.get("why_not_selected") or "").strip() in {"已选中", "SELECTED", "selected"}
    ]
    if len(selected) > 1:
        return f"{object_name}.capital_competition compared_capital_states identifies multiple selected states"
    if len(selected) == 1:
        selected_cash = safe_float(selected[0].get("remaining_deployable_cash"))
        post_cash = safe_float(capital.get("post_action_deployable_cash"))
        if selected_cash is not None and post_cash is not None and abs(selected_cash - post_cash) > 0.01:
            return f"{object_name}.capital_competition selected state remaining cash conflicts with post_action_deployable_cash"

    return ""


def validate_managed_position_review_contract(value: object, account: dict, object_name: str = "managed_position_reviews") -> str:
    """Validate decision-supplied, per-position review completeness only.

    This is deliberately not an action engine: it checks object coverage and
    required evidence fields, while leaving every action and conclusion to the
    Formal Decision actor.
    """
    managed = build_managed_position_projection(ROOT, account or {}).get("positions", [])
    if not managed:
        return ""
    if not isinstance(value, list) or not value:
        return f"{object_name} must be a non-empty list with one entry per managed position"
    by_code = {item["code"]: item for item in managed}
    covered: set[str] = set()
    for index, review in enumerate(value):
        if not isinstance(review, dict):
            return f"{object_name}[{index}] must be an object"
        code = normalize_code(review.get("security_code") or review.get("code") or "")
        if code not in by_code:
            return f"{object_name}[{index}] has unknown managed position"
        if code in covered:
            return f"{object_name} must cover each managed position exactly once"
        covered.add(code)
        required = (
            "current_action", "holding_state_risk_reward_evidence",
            "holding_thesis_status", "risk_reduction_or_exit_condition",
            "higher_efficiency_alternative", "capital_occupancy_reason",
            "continued_holding_opportunity_cost",
            "capital_use", "action_changes_now", "next_change_condition",
        )
        missing = [key for key in required if key not in review or review[key] in (None, "", [])]
        if missing:
            return f"{object_name}[{index}] missing required fields: {', '.join(missing)}"
        capital_use = review["capital_use"]
        if not isinstance(capital_use, dict) or not capital_use.get("continued_holding_vs_cash"):
            return f"{object_name}[{index}].capital_use requires continued_holding_vs_cash"
        if not capital_use.get("alternative_capital_uses_review"):
            return f"{object_name}[{index}].capital_use requires alternative_capital_uses_review"
        position_states = capital_use.get("position_capital_states")
        if not isinstance(position_states, dict):
            return f"{object_name}[{index}].capital_use requires position_capital_states"
        missing_states = [state for state in ("HOLD", "REDUCE", "EXIT") if not position_states.get(state)]
        if missing_states:
            return f"{object_name}[{index}].capital_use.position_capital_states missing: {', '.join(missing_states)}"
        action = str(review["current_action"]).strip()
        if action in {"降低风险", "退出"}:
            if review.get("action_changes_now") is not True:
                return f"{object_name}[{index}] reduce/exit must explicitly change action now"
            if not review.get("action_detail") or not review.get("capital_destination"):
                return f"{object_name}[{index}] reduce/exit requires action_detail and capital_destination"
        elif not isinstance(review["action_changes_now"], bool):
            return f"{object_name}[{index}].action_changes_now must be boolean"
    missing = [f"{item['name']}（{item['code']}）" for item in managed if item["code"] not in covered]
    if missing:
        return f"{object_name} is missing current managed positions: {', '.join(missing)}"
    return ""


def _managed_lifecycle_lines(value: object, account: dict) -> list[str]:
    managed = build_managed_position_projection(ROOT, account or {}).get("positions", [])
    if not managed:
        return []
    actions: dict[str, str] = {}
    if isinstance(value, dict):
        for key, action in value.items():
            code = _managed_position_code(key, managed)
            if code:
                actions[code] = str(action or "").strip()
    elif isinstance(value, str):
        for line in value.splitlines():
            matches = [item["code"] for item in managed if item["code"] in line]
            if len(matches) == 1:
                code = matches[0]
                actions[code] = line.split("：", 1)[1].strip() if "：" in line else line
    return [f"- {item['name']}（{item['code']}）：{actions.get(item['code'], '事实不足：未提供本轮持仓动作')}" for item in managed]


def validate_current_lifecycle_contract(value: object, account: dict, object_name: str = "lifecycle") -> str:
    """Validate current lifecycle semantics against the canonical account fact.

    Formal decisions and post-close reviews share this ingress contract.  A
    historical Trial/Confirm mention remains explanatory when explicitly
    marked as such, but it cannot be the current lifecycle of a held asset.
    """
    if not isinstance(value, dict):
        return ""
    membership = active_account_asset_codes(ROOT, account or {})
    held_codes = membership["etf"] | membership["stocks"]
    position_names = {
        normalize_code(first(position, "code", "symbol", "security_code", "instrument_code")): str(
            first(position, "name", "security_name", "instrument_name") or ""
        )
        for position in (account or {}).get("positions") or []
        if isinstance(position, dict)
    }
    opportunity_terms = ("观察", "Trial", "Confirm", "观察机会", "Trial机会", "Confirm机会")
    holding_terms = ("持有管理", "持仓管理", "降低风险", "退出", "持有")
    for security, action in value.items():
        text = str(action or "").strip()
        code = _lifecycle_object_code(security)
        if not code:
            security_text = str(security or "")
            code = next((candidate for candidate, name in position_names.items() if name and name in security_text), "")
        is_held = code in held_codes
        historical = _is_historical_lifecycle_explanation(text) or (
            "继续" in text and any(term in text for term in ("持有管理", "持仓管理", "降低风险", "退出"))
        )
        if is_held and any(term in text for term in opportunity_terms) and not historical:
            return f"{object_name}[{security}] uses opportunity lifecycle for a held asset; current action must be holding management"
        if not is_held and any(term in text for term in holding_terms) and not historical:
            return f"{object_name}[{security}] uses holding lifecycle for an unheld asset; current action must be observation or opportunity"
    return ""


def record_unrecoverable_review_prerequisite(account: dict, request: dict, trade_event: dict) -> tuple[bool, bool]:
    """Project an evidence-backed terminal review state, never a normal CASE."""
    assessment = request.get("historical_recovery_assessment")
    if request.get("interaction_scenario") != "POST_CLOSE_REVIEW" or not assessment:
        return False, False
    event_id = str(trade_event.get("event_id") or "")
    ok, reason = validate_unrecoverable_assessment(assessment, event_id)
    if not ok:
        raise ValueError(f"invalid unrecoverable review prerequisite: {reason}")
    market_date = str(assessment["review_target_market_date"])
    event_path = ROOT / "events" / "reviews" / f"{market_date}.json"
    prior = load_json(event_path) if event_path.exists() else {}
    if prior.get("event_type") in {"FORMAL_POST_CLOSE_REVIEW", "FORMAL_SCHEDULED_TRADE_REVIEW"}:
        raise RuntimeError("normal formal review already exists; cannot overwrite with terminal state")
    event = build_unrecoverable_review_event(
        assessment,
        request_id=str(request.get("request_id") or ""),
        created_at_beijing=datetime.now(SHANGHAI).isoformat(timespec="seconds"),
    )
    if prior == event:
        return True, True
    event_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json_write(event_path, event)
    upsert_formal_line(
        ROOT,
        EXPERIENCE.name,
        REVIEW_UNAVAILABLE_START,
        REVIEW_UNAVAILABLE_END,
        event_id,
        terminal_experience_line(assessment),
        before_heading="## 6. 版本维护记录",
    )
    return True, False


def sync_experience_case_mapping_index(review: dict) -> None:
    """Project canonical review trade→CASE mappings into the transaction index."""
    # Review mappings are the canonical owner; the transaction index is only a human projection.
    mappings = []

    def collect(value):
        if isinstance(value, dict):
            if value.get("trade_event_id") and value.get("case_id"):
                mappings.append((str(value["trade_event_id"]), str(value["case_id"])))
            for child in value.values():
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    collect(review.get("case_mapping") or {})
    if not mappings or not EXPERIENCE.exists():
        return
    text = EXPERIENCE.read_text(encoding="utf-8")
    lines = text.splitlines()
    changed = False
    for index, line in enumerate(lines):
        if not is_transaction_index_row(line) or "TRADE_EVENT:" not in line:
            continue
        for event_id, case_id in mappings:
            if f"<!-- TRADE_EVENT:{event_id} -->" not in line:
                continue
            parts = line.strip().strip("|").split("|")
            if len(parts) < 10:
                continue
            marker = f"<!-- TRADE_EVENT:{event_id} -->"
            # Rebuild the matched row from its table fields and append one
            # canonical marker. This repairs historical duplicate markers while
            # keeping the transaction identity and unrelated rows unchanged.
            without_markers = line.replace(marker, "").strip()
            if without_markers.startswith("|"):
                without_markers = without_markers[1:]
            normalized_parts = without_markers.split("|")
            if len(normalized_parts) < 10:
                continue
            remark = normalized_parts[9].strip()
            if "历史核验回执:historical-case-closure-20261230" in line:
                continue
            if case_ownership_is_pending(line):
                owners = {owner for trade, owner in mappings if trade == event_id}
                if owners != {case_id} or "CASE_ALLOCATIONS:" in line:
                    continue
                kept = [part.strip() for part in remark.split("；")
                        if part.strip() and not part.startswith("CASE归属待核验")
                        and not re.search(r"\bCASE-\d{8}-\d{2}\b", part)]
                normalized_parts[9] = "；".join([case_id, *kept])
            elif case_id not in remark:
                normalized_parts[9] = f"{case_id}；{remark}" if remark else case_id
            normalized_line = "|" + "|".join(normalized_parts) + f" {marker}"
            if normalized_line != line:
                lines[index] = normalized_line
                changed = True
            break
    if changed:
        newline = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
        write_formal_text_if_changed(ROOT, EXPERIENCE.name, newline)



def _purge_case_mapping_rows() -> None:
    """Remove legacy routing rows from the human CASE managed block."""
    text = EXPERIENCE.read_text(encoding="utf-8")
    start, end = text.find(CASE_DETAILS_START), text.find(CASE_DETAILS_END)
    if start < 0 or end < start:
        return
    body_start = start + len(CASE_DETAILS_START)
    block = text[body_start:end]
    kept = []
    for line in block.splitlines():
        stripped = line.strip()
        if (
            re.match(r"^\\d{8}[_-]", stripped)
            or re.match(r"^20\d{2}-\d{2}-\d{2}.*｜", stripped)
            or "TRADE_EVENT:" in stripped
            or "已归入CASE" in stripped
            or "待复盘CASE" in stripped
        ):
            continue
        kept.append(line)
    cleaned = "\n".join(kept).strip("\n")
    updated = text[:body_start] + "\n" + cleaned + "\n" + text[end:]
    write_formal_text_if_changed(ROOT, EXPERIENCE.name, updated)



_CASE_TEMPLATE_FIELDS = (
    "背景／生命周期",
    "关键证据",
    "执行",
    "结果",
    "判断质量",
    "执行质量",
    "风险收益质量",
    "资本使用效率",
    "最终结果／反事实",
    "经验",
)


def _case_detail_projection_entry(case_entry: str, case_id: str) -> str:
    """Build the shared human CASE template without manufacturing absent facts."""
    text = EXPERIENCE.read_text(encoding="utf-8")
    case_match = re.search(
        rf"^### (2\.\d+) {re.escape(case_id)}[:：]",
        text,
        re.MULTILINE,
    )
    if case_match:
        ordinal = int(case_match.group(1).split(".")[1])
    else:
        ordinals = [
            int(value)
            for value in re.findall(r"^### 2\.(\d+) CASE-", text, re.MULTILINE)
        ]
        ordinal = max(ordinals, default=2) + 1
    body = case_entry.strip()
    body_lines = body.splitlines()
    # CASE_MAPPING rows are audit metadata, never CASE_REVIEW prose.
    body_lines = [
        line for line in body_lines
        if not re.match(r"^\d{8}[_-].*｜- 已归入CASE-", line.strip())
        and not re.fullmatch(r'<a name="case-\d{8}-\d{2}"></a>', line.strip())
    ]
    body = "\n".join(body_lines).strip()
    body = re.sub(r"^### (?:2\.\d+ )?", "", body, count=1)
    if body.startswith(case_id):
        body = re.sub(rf"^{re.escape(case_id)}[：:]?\s*", "", body, count=1)
    title = body.splitlines()[0].split("｜", 1)[0].strip() if body else "CASE复盘"
    title = title or "CASE复盘"

    fields: dict[str, list[str]] = {name: [] for name in _CASE_TEMPLATE_FIELDS}
    current_field = ""
    unstructured: list[str] = []
    for line in body.splitlines():
        match = re.match(r"^-\s*(背景／生命周期|关键证据|执行|结果|判断质量|执行质量|风险收益质量|资本使用效率|最终结果／反事实|经验)：\s*(.*)$", line.strip())
        if match:
            current_field = match.group(1)
            if match.group(2):
                fields[current_field].append(match.group(2))
        elif current_field and line.startswith(("  ", "\t")):
            fields[current_field].append(line.strip())
        elif line.strip():
            unstructured.append(line.strip())
    if unstructured and not any(fields.values()):
        fields["背景／生命周期"].append("；".join(unstructured))
    rendered = [f"### 2.{ordinal} {case_id}：{title}"]
    for name in _CASE_TEMPLATE_FIELDS:
        value = "\n".join(fields[name]).strip() or "信息不足（现有正式复盘未记录该字段）"
        rendered.append(f"- {name}：{value}")
    return "\n".join(rendered)


def _case_lifecycle_update_text(root: Path, case_id: str, review: dict, updates: list[dict]) -> str:
    market_date = str(review.get("market_date") or "")
    status = next((str(item.get("case_status") or "").strip() for item in reversed(updates) if item.get("case_status")), "")
    reason = next((str(item.get("mapping_reason") or "").strip() for item in reversed(updates) if item.get("mapping_reason")), "")
    trade_lines = []
    for item in updates:
        event_id = str(item.get("trade_event_id") or "").strip()
        if not event_id:
            continue
        trade_path = root / "events" / "trades" / f"{event_id}.json"
        if not trade_path.exists():
            if str(item.get("case_status") or "").upper() == "RESOLVED":
                raise ValueError(f"resolved CASE update lacks canonical trade fact: {event_id}")
            continue
        trade = load_json(trade_path)
        if str(trade.get("code") or "") != str(item.get("security_code") or trade.get("code") or ""):
            raise ValueError(f"CASE update trade identity mismatch: {event_id}")
        if str(trade.get("execution_status") or "").upper() != "EXECUTED":
            raise ValueError(f"CASE update trade is not confirmed executed: {event_id}")
        side = str(trade.get("side") or "").upper()
        if str(item.get("case_status") or "").upper() == "RESOLVED" and side != "SELL":
            continue
        trade_lines.append(
            f"{trade.get('confirmed_at_beijing') or trade.get('executed_at_beijing') or '时间未记录'} "
            f"{side or '交易'} {trade.get('quantity', '数量未记录')}份@{trade.get('price', '价格未记录')}元 "
            f"(trade_event_id={event_id})"
        )
    if status.upper() == "RESOLVED" and not trade_lines:
        raise ValueError(f"resolved CASE update has no canonical executed SELL fact: {case_id}")
    parts = [f"状态={status or '未提供'}"]
    if trade_lines:
        parts.append("正式成交=" + "；".join(trade_lines))
    if reason:
        parts.append("复盘映射说明=" + reason)
    return f"- 后续正式复盘（{market_date}）：" + "；".join(parts)


def _append_case_update_field(entry: str, field: str, market_date: str, update_line: str) -> str:
    marker = f"后续正式复盘（{market_date}）"
    lines = entry.splitlines()
    field_prefix = f"- {field}："
    index = next((i for i, line in enumerate(lines) if line.startswith(field_prefix)), None)
    if index is None:
        raise ValueError(f"CASE template missing required field: {field}")
    section_end = next(
        (i for i in range(index + 1, len(lines)) if any(lines[i].startswith(f"- {name}：") for name in _CASE_TEMPLATE_FIELDS)),
        len(lines),
    )
    field_lines = lines[index + 1:section_end]
    update_pattern = re.compile(r"^\s*- 后续正式复盘（(\d{4}-\d{2}-\d{2})）：")
    other_lines = [line for line in field_lines if not update_pattern.match(line)]
    updates_by_date = {}
    for line in field_lines:
        match = update_pattern.match(line)
        if match and marker not in line:
            updates_by_date[match.group(1)] = line
    updates_by_date[market_date] = "  " + update_line
    updates = [updates_by_date[date] for date in sorted(updates_by_date)]
    lines[index + 1:section_end] = other_lines + updates
    return "\n".join(lines)


def _persist_existing_case_detail_projections(review: dict) -> None:
    """Project later canonical CASE lifecycle facts through the formal gateway."""
    if not EXPERIENCE.exists():
        return
    mapping = review.get("case_mapping") if isinstance(review.get("case_mapping"), dict) else {}
    updates = mapping.get("existing_case_updates") if isinstance(mapping.get("existing_case_updates"), list) else []
    grouped: dict[str, list[dict]] = {}
    for item in updates:
        if not isinstance(item, dict) or not str(item.get("case_id") or "").strip():
            continue
        if not str(item.get("case_status") or "").strip():
            continue
        grouped.setdefault(str(item["case_id"]).strip(), []).append(item)
    if not grouped:
        return
    text = EXPERIENCE.read_text(encoding="utf-8")
    start = text.find(CASE_DETAILS_START)
    end = text.find(CASE_DETAILS_END, start + len(CASE_DETAILS_START)) if start >= 0 else -1
    if start < 0 or end < 0:
        raise ValueError("canonical CASE detail managed block is missing")
    block = text[start + len(CASE_DETAILS_START):end]
    for case_id, case_updates in grouped.items():
        match = re.search(rf"^### 2\.(\d+) {re.escape(case_id)}[:：].*$", block, re.MULTILINE)
        if not match:
            raise ValueError(f"canonical existing CASE detail not found: {case_id}")
        next_heading = re.search(r"^### ", block[match.end():], re.MULTILINE)
        section_end = match.end() + next_heading.start() if next_heading else len(block)
        section_start = match.start()
        section = block[section_start:section_end].strip()
        if not all(re.search(rf"^- {re.escape(field)}：", section, re.MULTILINE) for field in _CASE_TEMPLATE_FIELDS):
            section = _case_detail_projection_entry(section, case_id)
        update_line = _case_lifecycle_update_text(ROOT, case_id, review, case_updates)
        market_date = str(review.get("market_date") or "")
        for field in ("背景／生命周期", "结果", "最终结果／反事实"):
            section = _append_case_update_field(section, field, market_date, update_line)
        block = block[:section_start] + "\n" + section + "\n" + block[section_end:]
    replace_formal_block(ROOT, EXPERIENCE.name, CASE_DETAILS_START, CASE_DETAILS_END, block.strip())


def _normalize_executed_trade_case_mapping(review: dict, market_date: str) -> dict:
    """Normalize mapping-required executed trades at the formal review owner.

    Existing CASE ownership is recovered from prior canonical reviews by exact
    security code. A first-seen executed exit without a lawful CASE is recorded
    as an explicit canonical ineligibility, never as a fabricated CASE.
    """
    normalized = json.loads(json.dumps(review))
    mapping = normalized.setdefault("case_mapping", {})
    existing = mapping.setdefault("existing_case_updates", [])
    ineligible = mapping.setdefault("ineligible_executed_trades", [])
    mapped_ids = {str(x.get("trade_event_id") or "") for x in existing if isinstance(x, dict)}
    ineligible_ids = {str(x.get("trade_event_id") or "") for x in ineligible if isinstance(x, dict)}
    prior_cases = {}
    review_dir = ROOT / "events" / "reviews"
    for path in sorted(review_dir.glob("*.json")) if review_dir.exists() else []:
        try:
            payload = load_json(path)
        except (OSError, ValueError, TypeError):
            continue
        def walk(value):
            if isinstance(value, dict):
                code = str(value.get("security_code") or "")
                case_id = str(value.get("case_id") or "")
                if code and case_id:
                    prior_cases.setdefault(code, (case_id, str(value.get("case_status") or "RESOLVED")))
                for child in value.values():
                    walk(child)
            elif isinstance(value, list):
                for child in value:
                    walk(child)
        walk(payload)
    # The transaction index is a canonical human projection of confirmed
    # trade facts and may contain the only durable owner for a continuation
    # trade when the originating review event is no longer present in the
    # checked-out review set. Recover only an unambiguous latest prior CASE
    # for the same security code; never infer one from conflicting owners.
    prior_index_cases: dict[str, set[str]] = {}
    prior_index_dates: dict[str, str] = {}
    pending_trade_ids: set[str] = set()
    prior_pending_dates: dict[str, str] = {}
    if EXPERIENCE.exists():
        try:
            experience = EXPERIENCE.read_text(encoding="utf-8")
        except OSError:
            experience = ""
        for line in experience.splitlines():
            if not is_transaction_index_row(line) or "TRADE_EVENT:" not in line:
                continue
            columns = [part.strip() for part in line.strip().strip("|").split("|")]
            if len(columns) < 10 or not re.match(r"^\d{6}$", columns[2]):
                continue
            trade_date = columns[0][:10]
            if case_ownership_excludes_auto_mapping(line):
                marker = re.search(r"<!--\s*TRADE_EVENT:([^\s>]+)\s*-->", line)
                if marker:
                    pending_trade_ids.add(marker[1])
                    code = columns[2]
                    prior_pending_dates[code] = min(prior_pending_dates.get(code, trade_date), trade_date)
                continue
            case_ids = _explicit_case_ids_from_text(columns[9])
            if not case_ids:
                continue
            code = columns[2]
            latest_date = prior_index_dates.get(code, "")
            if trade_date > latest_date:
                prior_index_dates[code] = trade_date
                prior_index_cases[code] = set(case_ids)
            elif trade_date == latest_date:
                prior_index_cases.setdefault(code, set()).update(case_ids)
    trade_dir = ROOT / "events" / "trades"
    for path in sorted(trade_dir.glob("*.json")) if trade_dir.exists() else []:
        try:
            trade = load_json(path)
        except (OSError, ValueError, TypeError):
            continue
        if str(trade.get("execution_status") or "").upper() != "EXECUTED":
            continue
        event_id = str(trade.get("event_id") or "")
        trade_date = str(trade.get("confirmed_at_beijing") or trade.get("executed_at_beijing") or "")[:10]
        if (not event_id or trade_date > market_date or event_id in mapped_ids or event_id in ineligible_ids
                or event_id in pending_trade_ids or audited_item(ROOT,trade)):
            continue
        code = str(trade.get("code") or "")
        case = prior_cases.get(code)
        if not case:
            indexed_cases = prior_index_cases.get(code) or set()
            if len(indexed_cases) == 1 and prior_index_dates.get(code, "") < trade_date:
                case = (next(iter(indexed_cases)), "PROJECTED_FORMAL_CASE")
        # Downstream review/CASE projections must consume the same effective
        # attribution truth as execution_attribution/decision_trade_link.
        # The immutable trade may intentionally retain linked_decision_id=null.
        from decision_trade_link import resolve_link
        effective_id, _decision, resolution = resolve_link(
            ROOT, trade, str(trade.get("linked_decision_id") or "")
        )
        if resolution == "CORRECTION_CONFLICT":
            raise RuntimeError(
                f"executed trade attribution conflict during review normalization: {event_id}"
            )
        effective_id = str(effective_id or trade.get("linked_decision_id") or "")
        if trade_date > "2026-12-25":
            # A prior-code lookup is not an ownership proof at current nodes.
            # Existing exact index mapping, or uniquely open quantity evidence,
            # is the only automatic continuation.
            existing_exact=[]
            if EXPERIENCE.exists():
                exp_text=EXPERIENCE.read_text(encoding="utf-8")
                for line in exp_text.splitlines():
                    if f"TRADE_EVENT:{event_id}" in line and is_transaction_index_row(line) and not case_ownership_excludes_auto_mapping(line):
                        existing_exact=_explicit_case_ids_from_text(line.split("|")[10])
                        break
                owner=exact_prior_case_owner(ROOT,trade,exp_text) if effective_id and not existing_exact else ""
            else:
                owner=""
            if existing_exact and trade_date!=market_date:
                continue
            owned=sorted(set(existing_exact or ([owner] if owner else [])))
            case=(owned[0],"PROJECTED_FORMAL_CASE") if len(owned)==1 else None
            if effective_id and not case:
                # Missing owner for a valid explicit decision is not a
                # declaration of ineligibility. Let the genuine CASE gate
                # expose the missing mapping instead of suppressing it.
                continue
        if case:
            existing.append({
                "trade_event_id": event_id,
                "decision_id": effective_id,
                "case_id": case[0],
                "security_code": code,
                "case_status": case[1] or "PROJECTED_FORMAL_CASE",
                "mapping_reason": "正式复盘后按authoritative trade event身份补齐该证券既有CASE归属；不重新推断交易判断。",
            })
            mapped_ids.add(event_id)
        elif trade_date == market_date and not (
                effective_id and code in prior_pending_dates and prior_pending_dates[code] < trade_date):
            # An explicitly linked continuation whose only prior owner is
            # pending is unresolved. Do not turn missing ownership evidence
            # into a terminal ineligibility for this otherwise valid fill.
            ineligible.append({
                "trade_event_id": event_id,
                "decision_id": effective_id,
                "security_code": code,
                "eligibility": "EXPLICIT_CANONICAL_INELIGIBILITY",
                "reason": "正式复盘已完成，但当前不存在该证券既有CASE，且本次退出不满足既有通用CASE intake语义；不创建新CASE。",
            })
            ineligible_ids.add(event_id)
    return normalized

def _persist_post_close_review_projections(account: dict, request: dict, review: dict, event: dict) -> None:
    """Complete all review projections for first write and safe idempotent replay."""
    market_date = str(event.get("market_date") or review.get("market_date") or "")
    if not market_date:
        return
    archive_entry = str(review.get("archive_entry") or "").strip()
    if archive_entry:
        upsert_formal_line(ROOT, ARCHIVE.name, REVIEW_ARCHIVE_START, REVIEW_ARCHIVE_END, market_date, archive_entry, before_heading="## 6. 历史Excel与专项数据来源")
    _purge_case_mapping_rows()
    experience_entry = str(review.get("experience_entry") or "").strip()
    if experience_entry:
        case_mode = str(review.get("case_mode") or "").upper()
        case_id = str(review.get("case_id") or "").strip()
        if case_mode.startswith("NEW_CASE_FROM_EXECUTED_") and case_id:
            case_entry = _case_detail_projection_entry(experience_entry, case_id)
            upsert_formal_line(ROOT, EXPERIENCE.name, CASE_DETAILS_START, CASE_DETAILS_END, case_id, case_entry, before_heading="## 3. 历史研究与专项回测")
        else:
            upsert_formal_line(ROOT, EXPERIENCE.name, REVIEW_EXPERIENCE_START, REVIEW_EXPERIENCE_END, market_date, experience_entry, before_heading="## 5. 研究与经验转化")
    _persist_existing_case_detail_projections(review)
    sync_experience_case_mapping_index(review)
    # Post-close review is the canonical boundary for execution attribution too.
    # Rebuild the read-only projection from canonical trade events after the
    # review has normalized CASE eligibility; never mutate trade facts here.
    try:
        from build_execution_quality import build as build_execution_quality
    except ModuleNotFoundError:
        from scripts.build_execution_quality import build as build_execution_quality
    atomic_json_write(ROOT / "data/state/execution_quality.json", build_execution_quality(ROOT))
    record_close_review_closure(account, request, review, event)


def _normalize_close_snapshot_reference(value: object) -> str:
    """Map actor timestamp references to the canonical close snapshot path."""
    reference = str(value or "").strip()
    if not reference or reference.startswith("data/market/snapshots/"):
        return reference
    parsed = parse_time(reference)
    if parsed is None:
        return reference
    return f"data/market/snapshots/{parsed.strftime('%Y-%m-%d_%H%M%S')}.json"


def _is_effective_close_timestamp(
    value: object,
    *,
    market_date: str,
    close_contract: dict,
) -> bool:
    """Accept the legal 15:00 price-effective boundary as a snapshot reference."""
    parsed = parse_time(value)
    effective = parse_time(close_contract.get("effective_market_time_beijing"))
    return bool(
        parsed
        and effective
        and parsed == effective
        and parsed.date().isoformat() == str(market_date).strip()
    )


def record_post_close_review(account: dict, request: dict, *, delivery_only: bool = False) -> tuple[bool, bool]:
    review = request.get("formal_review")
    legacy_full_day_compat = False
    interaction_scenario = str(request.get("interaction_scenario") or "").strip().upper()
    # Manual scheduled-task completions use this explicit ingress label; the
    # canonical owner treats it as the existing scheduled trade-review path
    # while preserving the original field in the persisted event.
    if interaction_scenario in {"MANUAL_TRADE_REVIEW", "CHATGPT_MANUAL_TRADE_REVIEW"}:
        interaction_scenario = "SCHEDULED_TRADE_REVIEW"
    # Legacy full-day Trade Review completions may predate the nested
    # formal_review object. Accept only the unambiguous frozen-title shape;
    # every other missing/invalid review remains fail-closed.
    if not review:
        binding = request.get("presentation_binding") if isinstance(request.get("presentation_binding"), dict) else {}
        report_type = str(request.get("report_type") or binding.get("report_type") or "").strip().upper()
        task_id = str(request.get("task_id") or binding.get("task_id") or "").strip()
        full_content = str(request.get("final_content") or binding.get("full_content") or "")
        review_title = full_content.splitlines()[0].strip() if full_content.splitlines() else ""
        if report_type == "ETF_TRADE_REVIEW" and task_id == "ETF交易复盘" and "完整日复盘" in review_title:
            review = {
                "review_scope": "FULL_DAY",
                "market_date": str(request.get("market_date") or "").strip(),
                "reviewed_at_beijing": str(request.get("requested_at_beijing") or "").strip(),
                "data_time": {},
            }
            legacy_full_day_compat = True
    if interaction_scenario not in {"SCHEDULED_REVIEW", "SCHEDULED_TRADE_REVIEW", "TRADE_REVIEW", "MANUAL_TRADE_REVIEW", "POST_CLOSE_REVIEW", "FORMAL_DECISION", "MIDDAY_REVIEW", "WEEKLY_REVIEW"} or not review:
        return False, False
    review_scope = str(review.get("review_scope") or "").strip().upper()
    request_phase = str(request.get("market_phase") or request.get("session_stage") or "").strip().upper()
    review_phase = str(review.get("market_phase") or review.get("session_stage") or "").strip().upper()
    is_midday_review = (
        interaction_scenario == "MIDDAY_REVIEW"
        or review_scope == "MORNING_SESSION_STAGE_ONLY"
        or "MIDDAY_BREAK" in {request_phase, review_phase}
    )
    market_date = str(review.get("market_date") or request.get("market_date") or account.get("last_confirmed_market_date") or "")
    if not market_date:
        raise RuntimeError("POST_CLOSE_REVIEW requires market_date")
    current_path = ROOT / "data" / "state" / "CURRENT.json"
    current_fact = load_json(current_path) if current_path.exists() else {}
    current_market_date = str(current_fact.get("market_date") or "")
    # market_date is the formal run/review date; CURRENT.market_date is the
    # latest valid market-fact date. A weekend formal decision may therefore
    # legitimately have market_date later than CURRENT.market_date. Weekdays
    # remain strict so an actually future trading date cannot pass this guard.
    try:
        is_weekend_formal_date = datetime.strptime(market_date, "%Y-%m-%d").date().weekday() >= 5
    except ValueError:
        is_weekend_formal_date = False
    if current_market_date and market_date > current_market_date and not is_weekend_formal_date:
        raise ValueError(
            f"POST_CLOSE_REVIEW market_date {market_date} is later than CURRENT.market_date {current_market_date}"
        )
    formal_occurrence = str(request.get("occurrence_id") or "").strip()
    is_formal_decision_production = is_formal_decision_completion(request)
    event_path = (
        ROOT / "events" / "reviews" / f"formal_{formal_occurrence}.json"
        if is_formal_decision_production and formal_occurrence
        else ROOT / "events" / "reviews" / f"{market_date}.json"
    )
    prior = load_json(event_path) if event_path.exists() else {}
    prior_review = prior.get("review") if isinstance(prior.get("review"), dict) else {}
    incoming_time = parse_time(
        review.get("reviewed_at_beijing")
        or review.get("updated_at_beijing")
        or request.get("requested_at_beijing")
        or request.get("request_time_beijing")
        or account.get("updated_at")
    )
    prior_time = parse_time(
        prior.get("reviewed_at_beijing")
        or prior.get("updated_at_beijing")
        or prior.get("account_updated_at")
    )
    replay_received = parse_time(request.get("requested_at_beijing") or request.get("request_time_beijing"))
    prior_updated = parse_time(prior.get("updated_at_beijing"))
    prior_binding = prior.get("presentation_binding") if isinstance(prior.get("presentation_binding"), dict) else {}
    request_binding = request.get("presentation_binding") if isinstance(request.get("presentation_binding"), dict) else {}
    same_canonical_identity = bool(
        str(prior_binding.get("report_id") or prior.get("report_id") or "").strip()
        and str(prior_binding.get("report_id") or prior.get("report_id") or "").strip()
        == str(request_binding.get("report_id") or request.get("report_id") or "").strip()
    )
    if prior_updated and replay_received and replay_received <= prior_updated and (review == prior_review or same_canonical_identity):
        # Exact replay of the already-persisted canonical review: repair all
        # downstream projections idempotently without revalidating historical
        # PIT against today's account or rewriting the canonical review event.
        # This preserves the same request/event identity while allowing a
        # previously interrupted handoff to complete its REPORT and closure.
        is_scheduled_trade_review = (
            str(request.get("request_type") or "").strip().upper() == "SCHEDULED_REVIEW_COMPLETION"
            and str(request.get("formal_fact_type") or "").strip().upper() == "FORMAL_SCHEDULED_TRADE_REVIEW"
            and str(request.get("interaction_scenario") or "").strip().upper() in {"SCHEDULED_TRADE_REVIEW", "CHATGPT_MANUAL_TRADE_REVIEW", "MANUAL_TRADE_REVIEW"}
        )
        if is_scheduled_trade_review:
            _persist_post_close_review_projections(account, request, prior_review, prior)
        else:
            _persist_existing_case_detail_projections(prior_review)
        return True, True
    # Normalize scheduled trade-review bindings at the canonical owner.
    # Legacy/recovery requests without a presentation binding remain compatible;
    # a present binding must satisfy the exact scheduled-delivery contract.
    raw_presentation_binding = request.get("presentation_binding")
    # Compatibility normalization for completions emitted before the binding
    # contract carried entry_mode. The top-level value is already validated by
    # the production identity contract below; copy it only in memory so replay
    # can consume the same frozen completion without editing the request,
    # creating a second completion, or weakening the equality check.
    if (
        isinstance(raw_presentation_binding, dict)
        and not str(raw_presentation_binding.get("entry_mode") or "").strip()
        and str(request.get("entry_mode") or "").strip()
    ):
        raw_presentation_binding = dict(raw_presentation_binding)
        raw_presentation_binding["entry_mode"] = str(request.get("entry_mode")).strip()
    # Legacy full-day Trade Review completions may carry the builder hash only
    # at the top level. Normalize it into the production binding only when it
    # exactly matches the frozen body; all other missing/mismatched shapes remain
    # fail-closed in _validate_presentation_binding.
    if isinstance(raw_presentation_binding, dict) and not str(raw_presentation_binding.get("content_hash") or "").strip():
        top_level_hash = str(request.get("content_hash") or "").strip()
        bound_content = str(
            request.get("final_content")
            or raw_presentation_binding.get("full_content")
            or ""
        )
        expected_bound_hash = hashlib.sha256(bound_content.encode("utf-8")).hexdigest()
        if top_level_hash and top_level_hash == expected_bound_hash:
            raw_presentation_binding = dict(raw_presentation_binding)
            raw_presentation_binding["content_hash"] = top_level_hash
            raw_presentation_binding["content_hash_source"] = str(
                request.get("content_hash_source") or "completion_builder"
            ).strip() or "completion_builder"
    # Legacy completions may carry the frozen body at the request top level
    # while omitting it from presentation_binding. Reconstruct this field only
    # in memory, and only when every available hash agrees with that body. A
    # present conflicting binding remains fail-closed.
    if (
        isinstance(raw_presentation_binding, dict)
        and not str(raw_presentation_binding.get("full_content") or "")
        and str(request.get("final_content") or raw_presentation_binding.get("final_content") or "")
    ):
        candidate_content = str(
            request.get("final_content")
            or raw_presentation_binding.get("final_content")
        )
        candidate_hash = hashlib.sha256(candidate_content.encode("utf-8")).hexdigest()
        top_level_hash = str(request.get("content_hash") or "").strip().lower()
        binding_hash = str(raw_presentation_binding.get("content_hash") or "").strip().lower()
        if (
            (not top_level_hash or not binding_hash or top_level_hash == binding_hash)
        ):
            raw_presentation_binding = dict(raw_presentation_binding)
            raw_presentation_binding["full_content"] = candidate_content
    trade_review_request_type = str(request.get("request_type") or "").strip().upper()
    trade_review_source = str(request.get("source") or "").strip().upper()
    trade_review_fact_type = str(request.get("formal_fact_type") or "").strip().upper()
    trade_review_task_id = str((raw_presentation_binding or {}).get("task_id") or "").strip()
    trade_review_sources = {"CHATGPT_SCHEDULED_TRADE_REVIEW_ACTOR", "CHATGPT_SCHEDULED_TRADE_REVIEW", "CHATGPT_MANUAL_TRADE_REVIEW", "CHATGPT_DIRECT_GITHUB_CONTENTS_WRITER",
                            "CHATGPT_MANUAL_SCHEDULED_FORMAL_ANALYSIS", "CHATGPT_SCHEDULED_FORMAL_ANALYSIS"}
    # Missing transport metadata is a warning-compatible legacy shape. Explicit
    # conflicting metadata remains fail-closed and cannot be reclassified.
    if trade_review_fact_type == "FORMAL_SCHEDULED_TRADE_REVIEW" and trade_review_task_id == "ETF交易复盘":
        expected_entry = {"CHATGPT_MANUAL_SCHEDULED_FORMAL_ANALYSIS": "MANUAL_SCHEDULED_TASK",
                          "CHATGPT_SCHEDULED_FORMAL_ANALYSIS": "AUTOMATIC_SCHEDULED_TASK"}.get(trade_review_source)
        if expected_entry and str(request.get("entry_mode") or "").strip().upper() != expected_entry:
            raise ValueError("scheduled trade review completion source/entry_mode mismatch")
        if trade_review_request_type and trade_review_request_type != "SCHEDULED_REVIEW_COMPLETION":
            raise ValueError("scheduled trade review completion request_type mismatch")
        if trade_review_source and trade_review_source not in trade_review_sources:
            raise ValueError("scheduled trade review completion source mismatch")
    is_trade_review_production = (
        trade_review_request_type in {"", "SCHEDULED_REVIEW_COMPLETION"}
        and trade_review_source in {"", *trade_review_sources}
        and trade_review_fact_type == "FORMAL_SCHEDULED_TRADE_REVIEW"
        and trade_review_task_id == "ETF交易复盘"
    )
    is_formal_decision_production = is_formal_decision_completion(request)
    if is_trade_review_production:
        entry_mode = str(request.get("entry_mode") or "").strip().upper()
        if entry_mode not in {"MANUAL_CONVERSATION", "MANUAL_SCHEDULED_TASK", "AUTOMATIC_SCHEDULED_TASK"}:
            raise ValueError("scheduled trade review production requires a registered manual or automatic entry mode")
        binding_entry_mode = str((raw_presentation_binding or {}).get("entry_mode") or "").strip().upper()
        if binding_entry_mode != entry_mode:
            raise ValueError("scheduled trade review production entry_mode must match presentation_binding.entry_mode")
    if is_formal_decision_production:
        entry_mode = str(request.get("entry_mode") or "").strip().upper()
        if entry_mode not in {"MANUAL_CONVERSATION", "MANUAL_SCHEDULED_TASK", "AUTOMATIC_SCHEDULED_TASK"}:
            raise ValueError("formal decision production requires a registered entry mode")
        binding_entry_mode = str((raw_presentation_binding or {}).get("entry_mode") or "").strip().upper()
        if binding_entry_mode != entry_mode:
            raise ValueError("formal decision production entry_mode must match presentation_binding.entry_mode")
    presentation_binding = (
        _validate_presentation_binding(
            raw_presentation_binding,
            "ETF_FORMAL_DECISION" if is_formal_decision_production else "ETF_TRADE_REVIEW",
            strict_production=is_trade_review_production or is_formal_decision_production,
            _delivery_only=delivery_only,
        )
        if raw_presentation_binding is not None
        else {}
    )
    if is_trade_review_production and not delivery_only:
        validate_trade_review_presentation_semantics(
            ROOT,
            review,
            str((presentation_binding or {}).get("full_content") or request.get("final_content") or ""),
        )
    if presentation_binding:
        presentation_binding["request_id"] = str(request.get("request_id") or "")
        presentation_binding["report_id"] = (
            f"etf_formal_decision:{presentation_binding.get('task_run_id') or request.get('request_id')}"
            if is_formal_decision_production
            else f"etf_trade_review:{presentation_binding.get('task_run_id') or request.get('request_id')}"
        )
    data_time = dict(review.get("data_time")) if isinstance(review.get("data_time"), dict) else {}
    if is_midday_review:
        # Midday Scheduled Review is a valid stage review, not a 15:00 close review.
        # Preserve the frozen morning boundary and bypass the close-only contract;
        # the same canonical review event/report path remains the sole delivery chain.
        data_time["close_data_status"] = "MORNING_STAGE_REFERENCE"
        data_time["close_data_gap"] = (
            "This is a MORNING stage review bounded by the 11:30 A-share boundary; "
            "it is not a full-day session close."
        )
        review = dict(review)
        review["data_time"] = normalize_verified_close_data_time(data_time)
    else:
        current_path = ROOT / "data" / "state" / "CURRENT.json"
        current = load_json(current_path) if current_path.exists() else {}
        close_contract = build_close_data_contract(ROOT, current)
        raw_close_snapshot_reference = data_time.get("close_snapshot") or review.get("close_snapshot")
        supplied_close_snapshot = _normalize_close_snapshot_reference(raw_close_snapshot_reference)
        canonical_close_snapshot = _normalize_close_snapshot_reference(close_contract.get("latest_snapshot"))
        effective_close_timestamp = _is_effective_close_timestamp(
            raw_close_snapshot_reference,
            market_date=market_date,
            close_contract=close_contract,
        )
        canonical_close_verified = (
            close_contract.get("status") == "VERIFIED_SESSION_CLOSE"
            and close_contract.get("verified_session_close") is True
            and close_contract.get("market_date") == market_date
            and bool(canonical_close_snapshot)
        )
        # A present verified close with a mismatched request reference is
        # stale/ambiguous unless the actor supplied the exact legal 15:00
        # effective boundary. The latter resolves to the canonical provider
        # snapshot captured after 15:00; all other mismatches remain fail-closed.
        if (
            canonical_close_verified
            and supplied_close_snapshot
            and supplied_close_snapshot != canonical_close_snapshot
            and not effective_close_timestamp
        ):
            return False, False
        close_verified = canonical_close_verified and (
            supplied_close_snapshot == canonical_close_snapshot
            or effective_close_timestamp
            or (delivery_only and not supplied_close_snapshot)
        )
        # Review completion is independent from close-data completeness. Preserve
        # the canonical close contract when available; otherwise persist an explicit
        # degraded review with the missing/invalid evidence boundary. Never invent
        # a close snapshot or promote an intraday fact to 15:00.
        if close_verified:
            data_time["close_data_status"] = "VERIFIED_SESSION_CLOSE"
            data_time["close_snapshot"] = canonical_close_snapshot
            data_time.pop("close_data_gap", None)
        else:
            data_time["close_data_status"] = str(close_contract.get("status") or "UNVERIFIED")
            data_time["close_data_gap"] = (
                "VERIFIED_SESSION_CLOSE unavailable for this market date; review completed "
                "with degraded/incomplete evidence and no inferred close."
            )
            data_time.pop("close_snapshot", None)
        review = dict(review)
        review["data_time"] = data_time
    if not delivery_only:
        lifecycle_error = validate_current_lifecycle_contract(review.get("lifecycle"), account)
        if lifecycle_error:
            raise ValueError(f"invalid formal review lifecycle contract: {lifecycle_error}")
    review_lifecycle = review.get("holding_actions") or review.get("lifecycle")
    if not review_lifecycle and isinstance(review.get("holdings"), list):
        review_lifecycle = {
            str(item.get('code') or ""): item.get("action") or item.get("actual_execution") or "HOLD_REVIEW"
            for item in review.get("holdings")
            if isinstance(item, dict) and str(item.get('code') or "").strip()
        }
        review["holding_actions"] = review_lifecycle
    if legacy_full_day_compat and not review_lifecycle:
        # The legacy body already contains one dedicated paragraph per current
        # managed position, but predates the structured field. Reconstruct only
        # structural coverage for canonical projection; this is not a lifecycle
        # decision and does not alter the frozen review text.
        legacy_positions = build_managed_position_projection(ROOT, account or {}).get("positions", [])
        review_lifecycle = {
            str(item.get('code') or ""): "HOLD_REVIEW"
            for item in legacy_positions
            if str(item.get('code') or "").strip()
        }
        review = dict(review)
        review["managed_positions"] = review_lifecycle
    if not delivery_only:
        managed_error = validate_managed_position_lifecycle(review_lifecycle, account, "formal_review.managed_positions")
        if managed_error:
            raise ValueError(f"invalid formal review managed-position contract: {managed_error}")
    managed_projection = build_managed_position_projection(ROOT, account)
    review = _normalize_executed_trade_case_mapping(review, market_date)
    payload = {"market_date": market_date, "account_updated_at": account.get("updated_at"), "formal_review": review, "presentation_binding": presentation_binding}
    fingerprint = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    prior = load_json(event_path) if event_path.exists() else {}
    if prior.get("fingerprint") == fingerprint:
        # Event existence is not proof that downstream projections completed.
        persisted_review = prior.get("review") if isinstance(prior.get("review"), dict) else review
        _persist_post_close_review_projections(account, request, persisted_review, prior)
        return True, True
    if prior_time and incoming_time and incoming_time < prior_time:
        # A stale review cannot replace canonical event/PIT facts, but its
        # already-canonical lifecycle mapping may still repair human CASE
        # projections through the same formal-file gateway.
        prior_review = prior.get("review") if isinstance(prior.get("review"), dict) else {}
        _persist_existing_case_detail_projections(prior_review)
        return True, True
    review_time = (incoming_time or datetime.now(SHANGHAI)).isoformat(timespec="seconds")
    event = {"event_type": "FORMAL_SCHEDULED_TRADE_REVIEW" if is_trade_review_production else "FORMAL_POST_CLOSE_REVIEW", "source": request.get("source"), "entry_mode": request.get("entry_mode"), "market_date": market_date, "account_updated_at": account.get("updated_at"), "fingerprint": fingerprint, "request_id": request.get("request_id"), "report_id": presentation_binding.get("report_id", ""), "content_hash": presentation_binding.get("content_hash", ""), "review": review, "presentation_binding": presentation_binding, "managed_position_sell_review": managed_projection, "updated_at_beijing": datetime.now(SHANGHAI).isoformat(timespec="seconds")}
    event["reviewed_at_beijing"] = review_time
    event_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json_write(event_path, event)
    _persist_post_close_review_projections(account, request, review, event)
    return True, False


def _validate_presentation_binding(binding: dict, report_type: str, strict_production: bool = False, _delivery_only: bool = False) -> dict:
    if not isinstance(binding, dict):
        raise ValueError("scheduled completion presentation_binding must be an object")
    # request_id is the durable business identity. Platform runtime fields are
    # optional observability metadata and must never block delivery.
    required = ("task_id", "request_id", "report_id", "full_content")
    missing = [key for key in required if not str(binding.get(key) or "").strip()]
    if missing:
        raise ValueError("scheduled completion presentation_binding missing:" + ",".join(missing))
    if str(binding.get("report_type") or "") != report_type:
        raise ValueError("scheduled completion presentation_binding report_type mismatch")
    content = str(binding["full_content"])
    expected_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    supplied_hash = str(binding.get("content_hash") or "").strip()
    supplied_hash_source = str(binding.get("content_hash_source") or "").strip()
    binding_warning = ""
    if strict_production:
        if not _delivery_only and not str(binding.get("occurrence_id") or "").strip():
            raise ValueError("scheduled trade review production binding requires occurrence_id")
        if not supplied_hash and not _delivery_only:
            raise ValueError("scheduled trade review production binding requires content_hash")
        # A delivery-only replay may repair a historical completion whose
        # binding predates the content-hash field; the canonical owner below
        # recomputes the hash from the frozen body before persisting the event.
        # Normal production completion remains fail-closed on missing hashes.
        # content_hash is an audit field, not a notification prerequisite.
        # The frozen full_content is the sole delivery payload.  Preserve the
        # mismatch as a warning and normalize the binding to the content that
        # will actually be delivered; do not block the ETF review handoff.
        if supplied_hash and supplied_hash != expected_hash:
            binding_warning = "content_hash_mismatch"
        else:
            binding_warning = ""
        if supplied_hash_source not in {"", "completion_builder"}:
            binding_warning = binding_warning or "content_hash_source_mismatch"
    # Historical/recovery compatibility remains available when strict_production
    # is false. Current Trade Review production must use the builder-produced
    # immutable hash and source contract above.
    binding = dict(binding)
    binding["content_hash"] = expected_hash
    binding["content_hash_source"] = "completion_builder" if supplied_hash else "canonical_owner"
    if binding_warning:
        binding["content_hash_warning"] = binding_warning
    return binding



def _extract_scheduled_review_final_content(request: dict) -> str:
    """Return the one canonical frozen body from a completion ingress.

    Task-interface envelopes have historically used both FINAL_CONTENT and
    final_content.  This is the only compatibility boundary: once extracted,
    every downstream owner uses this single value and recomputes its hash.
    """
    values = [
        request.get("final_content"),
        request.get("FINAL_CONTENT"),
        request.get("full_content"),
    ]
    non_empty = [str(value) for value in values if str(value or "").strip()]
    if not non_empty:
        return ""
    if any(value != non_empty[0] for value in non_empty[1:]):
        raise ValueError("scheduled system review completion contains conflicting frozen content fields")
    return non_empty[0]



def _validate_scheduled_system_review_identity(request: dict) -> None:
    """Fail closed when a System Review completion is misclassified or cross-bound."""
    # Some already-frozen scheduled-task completions contain the complete
    # system-review identity but omit this transport discriminator. Normalize
    # only that narrow legacy shape before the existing strict identity gates;
    # do not infer task, source, runtime identity, or business content.
    if (
        not str(request.get("request_type") or "").strip()
        and str(request.get("formal_fact_type") or "").strip() == "FORMAL_SCHEDULED_SYSTEM_REVIEW"
        and str(request.get("task_id") or "").strip() == "ETF系统复核"
        and str(request.get("interaction_scenario") or "").strip().upper() == "SCHEDULED_SYSTEM_REVIEW"
    ):
        request["request_type"] = "SCHEDULED_REVIEW_COMPLETION"
    if str(request.get("request_type") or "").strip() != "SCHEDULED_REVIEW_COMPLETION":
        raise ValueError("scheduled system review completion request_type mismatch")
    if str(request.get("task_id") or "").strip() != "ETF系统复核":
        raise ValueError("scheduled system review completion task_id mismatch")
    entry_mode = str(request.get("entry_mode") or "").strip().upper()
    if entry_mode not in {"MANUAL_CONVERSATION", "MANUAL_SCHEDULED_TASK", "AUTOMATIC_SCHEDULED_TASK"}:
        raise ValueError("scheduled system review completion entry_mode is not registered")
    if str(request.get("interaction_scenario") or "").strip().upper() != "SCHEDULED_SYSTEM_REVIEW":
        raise ValueError("scheduled system review completion interaction_scenario mismatch")
    if "presentation_binding" in request and not isinstance(request.get("presentation_binding"), dict):
        raise ValueError("scheduled system review presentation_binding must be an object")
    binding = request.get("presentation_binding")
    if isinstance(binding, dict):
        binding_task = str(binding.get("task_id") or "").strip()
        binding_mode = str(binding.get("entry_mode") or "").strip().upper()
        if binding_task and binding_task != "ETF系统复核":
            raise ValueError("scheduled system review presentation task_id mismatch")
        if binding_mode and binding_mode != entry_mode:
            raise ValueError("scheduled system review presentation entry_mode mismatch")
    review = request.get("system_review")
    origin_source = str(review.get("source") or "").strip() if isinstance(review, dict) else ""
    origin_mode = str(review.get("entry_mode") or "").strip().upper() if isinstance(review, dict) else ""
    origin_mapping = {
        "CHATGPT_SCHEDULED_SYSTEM_REVIEW": "AUTOMATIC_SCHEDULED_TASK",
        "CHATGPT_SCHEDULED_SYSTEM_REVIEW_ACTOR": "AUTOMATIC_SCHEDULED_TASK",
        "CHATGPT_MANUAL_SCHEDULED_SYSTEM_REVIEW": "MANUAL_SCHEDULED_TASK",
        "CHATGPT_MANUAL_SYSTEM_REVIEW": "MANUAL_CONVERSATION",
    }
    # The live task contract permits omitted nested origin metadata. The
    # canonical owner independently rejects any supplied partial or conflicting
    # identity while preserving the top-level completion identity gate.
    if origin_source or origin_mode:
        if not origin_source or not origin_mode:
            raise ValueError("scheduled system review origin identity is incomplete")
        if origin_source not in origin_mapping or origin_mapping[origin_source] != origin_mode:
            raise ValueError("scheduled system review origin source/entry_mode mismatch")
        if origin_mode != entry_mode:
            raise ValueError("scheduled system review origin entry_mode does not match completion entry_mode")


def record_scheduled_system_review(request: dict) -> tuple[bool, bool]:
    if str(request.get("formal_fact_type") or "") != "FORMAL_SCHEDULED_SYSTEM_REVIEW":
        return False, False
    _validate_scheduled_system_review_identity(request)
    raw_binding = request.get("presentation_binding")
    # Normalize incomplete bindings from the same completion envelope before
    # validation. A binding object may exist while omitting one or more fields;
    # rejecting it outright strands an otherwise valid frozen completion before
    # the canonical event owner. Never read history or invent a second identity.
    top_task_run_id = str(request.get("task_run_id") or "").strip()
    top_occurrence_id = str(request.get("occurrence_id") or top_task_run_id).strip()
    top_request_id = str(request.get("request_id") or "").strip()
    # Manual system-review completions may legitimately arrive without platform
    # task_run_id/occurrence_id.  Use the immutable request_id as a local
    # canonical fallback for event/report binding, and record the degradation;
    # never synthesize or claim a platform runtime identity.
    identity_fallback = not top_task_run_id and bool(top_request_id)
    if identity_fallback:
        top_task_run_id = top_request_id
        top_occurrence_id = top_request_id
    if not isinstance(raw_binding, dict):
        raw_binding = {}
    else:
        raw_binding = dict(raw_binding)
    final_content = _extract_scheduled_review_final_content(request)
    fallback_fields = {
        "report_type": "ETF_SYSTEM_REVIEW",
        "task_id": str(request.get("task_id") or "ETF系统复核"),
        "task_run_id": top_task_run_id,
        "occurrence_id": top_occurrence_id,
        "request_id": top_request_id,
        "report_id": str(request.get("report_id") or "").strip(),
        "full_content": final_content,
    }
    for key, fallback in fallback_fields.items():
        if not str(raw_binding.get(key) or "").strip() and str(fallback or "").strip():
            raw_binding[key] = fallback
    if identity_fallback:
        raw_binding["identity_mode"] = "REQUEST_ID_FALLBACK"
        raw_binding["platform_identity_available"] = False
    if not str(raw_binding.get("content_hash") or "").strip() and str(raw_binding.get("full_content") or "").strip():
        raw_binding["content_hash"] = hashlib.sha256(str(raw_binding["full_content"]).encode("utf-8")).hexdigest()
    if not str(raw_binding.get("content_hash_source") or "").strip():
        raw_binding["content_hash_source"] = "canonical_owner_normalization"
    if not raw_binding.get("report_id") and raw_binding.get("task_run_id"):
        raw_binding["report_id"] = f"etf_system_review:{raw_binding['task_run_id']}"
    if not raw_binding.get("full_content"):
        raise ValueError("scheduled system review completion requires frozen final_content")
    binding = _validate_presentation_binding(raw_binding, "ETF_SYSTEM_REVIEW")
    occurrence = str(binding["task_run_id"])
    event_path = ROOT / "events" / "reviews" / f"system_{occurrence}.json"
    payload = {
        "event_type": "FORMAL_SCHEDULED_SYSTEM_REVIEW",
        "occurrence_id": occurrence,
        "request_id": request.get("request_id"),
        "reviewed_at_beijing": request.get("requested_at_beijing"),
        "presentation_binding": binding,
        "review": request.get("system_review") or {},
    }
    payload["fingerprint"] = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    prior = load_json(event_path) if event_path.exists() else {}
    if prior and prior.get("fingerprint") != payload["fingerprint"]:
        raise ValueError("scheduled system review occurrence is immutable")
    # The canonical System Review owner must project the frozen completion to
    # the shared REPORT contract in the same transaction boundary as the event.
    # Event-only persistence leaves decision-notification.yml with a valid
    # review event but no REPORT input, so the guarded sender fails closed and
    # no主动通知 is produced.  Keep the event as the sole source of content;
    # this projection is idempotent and never scans history or creates a second
    # notification path.
    system_review = request.get("system_review") if isinstance(request.get("system_review"), dict) else {}
    market_date = str(
        request.get("market_date")
        or system_review.get("market_date")
        or system_review.get("a_share_latest_formal_market_date")
        or str(request.get("requested_at_beijing") or "")[:10]
        or ""
    ).strip()
    report_id = str(binding.get("report_id") or f"etf_system_review:{occurrence}").strip()
    full_content = str(binding.get("full_content") or "")
    if not market_date:
        raise ValueError("scheduled system review completion requires effective market_date")
    report_path = ROOT / "requests" / "report_delivery" / f"{report_id.replace(':', '__')}.json"
    report = {
        "schema_version": "1.0",
        "event_type": "REPORT_DELIVERY_REQUEST",
        "channel": "REPORT",
        "report_type": "ETF_SYSTEM_REVIEW",
        "report_id": report_id,
        "request_id": str(request.get("request_id") or ""),
        "task_id": str(binding.get("task_id") or "ETF系统复核"),
        "task_run_id": str(binding.get("task_run_id") or occurrence),
        "generated_at": str(request.get("requested_at_beijing") or ""),
        "effective_market_date": market_date,
        "source_actor": str(request.get("source") or "CHATGPT_SCHEDULED_SYSTEM_REVIEW_ACTOR"),
        "source_reference": f"canonical-review-completion:events/reviews/system_{occurrence}.json",
        "title": "【ETF系统复核】",
        "summary": "Canonical system review completion; deliver the frozen report unchanged.",
        "full_content": full_content,
        "content_hash": hashlib.sha256(full_content.encode("utf-8")).hexdigest(),
        "idempotency_key": "ETF_SYSTEM_REVIEW:" + str(binding.get("task_run_id") or occurrence),
        "delivery_mode": "FULL_REPORT",
        "no_trade_authority": True,
    }
    if report_path.exists() and load_json(report_path) != report:
        raise RuntimeError("current system review REPORT_DELIVERY_REQUEST identity/content mismatch")
    if not report_path.exists():
        report_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json_write(report_path, report)
    if not prior:
        event_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json_write(event_path, payload)
        return True, False
    return True, True


def record_formal_decision_report_event(request: dict, bds: dict | None = None) -> tuple[bool, bool, str]:
    """Project one frozen Formal Decision body directly to the shared review-event notification chain."""
    # Project the exact frozen presentation at the canonical owner. Historical
    # BDS callers may still pass their source envelope, but new completion
    # callers are validated from the completion itself.
    direct_completion = bds is None
    source = bds if isinstance(bds, dict) else request
    binding = source.get("presentation_binding") if isinstance(source.get("presentation_binding"), dict) else {}
    identity = {
        "request_id": str(source.get("request_id") or request.get("request_id") or "").strip(),
        "parent_request_id": str(source.get("parent_request_id") or request.get("parent_request_id") or (request.get("request_id") if direct_completion else source.get("request_id")) or "").strip(),
        "decision_id": str(source.get("decision_id") or request.get("decision_id") or binding.get("decision_id") or binding.get("report_id") or request.get("request_id") or "").strip(),
        "binding_request_id": str(binding.get("request_id") or source.get("request_id") or request.get("request_id") or "").strip(),
        "binding_parent_request_id": str(binding.get("parent_request_id") or source.get("parent_request_id") or (request.get("request_id") if direct_completion else source.get("request_id")) or "").strip(),
        "binding_decision_id": str(binding.get("decision_id") or source.get("decision_id") or request.get("decision_id") or binding.get("report_id") or request.get("request_id") or "").strip(),
    }
    if any(not value for value in identity.values()):
        raise ValueError("Formal Decision canonical event requires complete request/parent/decision identity")
    # A current-main runtime completion deliberately has no parent market-fact request.\n    # The completion itself is the durable handoff, so its request identity is\n    # also the canonical parent binding. Legacy/BDS projections still retain a\n    # distinct parent when one is supplied.
    if (
        identity["binding_request_id"] != identity["request_id"]
        or identity["binding_parent_request_id"] != identity["parent_request_id"]
        or identity["binding_decision_id"] != identity["decision_id"]
    ):
        raise ValueError("Formal Decision canonical event presentation identity mismatch")
    if not direct_completion and str(request.get("parent_request_id") or "").strip() != identity["parent_request_id"]:
        raise ValueError("Formal Decision canonical event completion parent mismatch")
    full_content = str(source.get("presentation_content") or binding.get("full_content") or source.get("final_content") or "")
    task_run_id = str(source.get("task_run_id") or binding.get("task_run_id") or "").strip()
    if not full_content or not task_run_id:
        raise ValueError("Formal Decision canonical event requires frozen content and task_run_id")
    content_hash = hashlib.sha256(full_content.encode("utf-8")).hexdigest()
    supplied_bds_hash = str(source.get("content_hash") or "").strip()
    supplied_binding_hash = str(binding.get("content_hash") or "").strip()
    # Formal Decision uses the same single-owner rule as Scheduled Review:
    # derive the audit hash from the already frozen presentation content.
    hash_warning = str(binding.get("content_hash_warning") or "").strip()
    hash_source = (
        "canonical_owner_normalized_after_mismatch"
        if hash_warning == "content_hash_mismatch"
        else "audit_supplied" if (supplied_bds_hash or supplied_binding_hash)
        else "canonical_owner"
    )
    binding = {
        "report_type": "ETF_FORMAL_DECISION",
        "task_id": str(source.get("task_id") or binding.get("task_id") or "ETF正式决策"),
        "task_run_id": task_run_id,
        "report_id": str(source.get("report_id") or binding.get("report_id") or f"ETF_FORMAL_DECISION:{task_run_id}"),
        "request_id": identity["request_id"],
        "parent_request_id": identity["parent_request_id"],
        "decision_id": identity["decision_id"],
        "title": "【ETF正式决策】",
        "full_content": full_content,
        "content_hash": content_hash,
        "content_hash_source": hash_source,
    }
    if hash_warning:
        binding["content_hash_warning"] = hash_warning
    occurrence = str(source.get("occurrence_id") or binding.get("occurrence_id") or task_run_id)
    payload = {
        "event_type": "FORMAL_DECISION_REPORT",
        "occurrence_id": occurrence,
        "request_id": identity["request_id"],
        "parent_request_id": identity["parent_request_id"],
        "decision_id": identity["decision_id"],
        "reviewed_at_beijing": str(source.get("requested_at_beijing") or request.get("requested_at_beijing") or ""),
        "presentation_binding": binding,
        "formal_decision": source.get("decision_response") or source.get("formal_decision") or {},
        # Preserve the request-bound evidence packet as audit metadata.  The
        # canonical event must show whether Discovery/Hyperliquid were actually
        # carried into this completion; absence is reported, never converted
        # into a business zero or a trade prohibition.
        "fact_summary": source.get("fact_summary") if isinstance(source.get("fact_summary"), dict) else {},
        "evidence_consumption_audit": source.get("evidence_consumption_audit") if isinstance(source.get("evidence_consumption_audit"), dict) else {},
        "source_completion_path": str(source.get("_ingress_path") or "") if direct_completion else "",
        "source_bds_path": "" if direct_completion else str(source.get("target_path") or ""),
    }
    if direct_completion and isinstance(source.get("execution_price_references"), list):
        payload["execution_price_references"] = source["execution_price_references"]
    payload["fingerprint"] = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    event_path = ROOT / "events" / "reviews" / f"formal_{occurrence}.json"
    # The Formal Decision canonical owner must project the same frozen
    # completion to the shared REPORT contract in the same transaction
    # boundary as the event. This keeps audit/replay durable after delivery.
    report_id = str(binding.get("report_id") or f"ETF_FORMAL_DECISION:{task_run_id}").strip()
    report_path = ROOT / "requests" / "report_delivery" / f"{report_id.replace(':', '__')}.json"
    effective_market_date = str(
        source.get("market_date")
        or str(source.get("requested_at_beijing") or request.get("requested_at_beijing") or "")[:10]
        or ""
    ).strip()
    report = {
        "schema_version": "1.0",
        "event_type": "REPORT_DELIVERY_REQUEST",
        "channel": "REPORT",
        "report_type": "ETF_FORMAL_DECISION",
        "report_id": report_id,
        "request_id": identity["request_id"],
        "task_id": str(binding.get("task_id") or "ETF正式决策"),
        "task_run_id": task_run_id,
        "generated_at": str(source.get("requested_at_beijing") or request.get("requested_at_beijing") or ""),
        "effective_market_date": effective_market_date,
        "source_actor": str(source.get("source") or "CHATGPT_SCHEDULED_FORMAL_ANALYSIS_ACTOR"),
        "source_reference": f"canonical-review-completion:events/reviews/formal_{occurrence}.json",
        "title": "【ETF正式决策】",
        "summary": "Canonical Formal Decision completion; deliver the frozen report unchanged.",
        "full_content": full_content,
        "content_hash": content_hash,
        "idempotency_key": "ETF_FORMAL_DECISION:" + task_run_id,
        "delivery_mode": "FULL_REPORT",
        "no_trade_authority": True,
    }
    if report_path.exists() and load_json(report_path) != report:
        raise RuntimeError("current Formal Decision REPORT_DELIVERY_REQUEST identity/content mismatch")
    if not report_path.exists():
        report_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json_write(report_path, report)
    prior = load_json(event_path) if event_path.exists() else {}
    if prior and prior.get("fingerprint") != payload["fingerprint"]:
        raise ValueError("Formal Decision occurrence is immutable")
    if not prior:
        event_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json_write(event_path, payload)
        return True, False, str(event_path.relative_to(ROOT)).replace("\\", "/")
    return True, True, str(event_path.relative_to(ROOT)).replace("\\", "/")


def record_close_review_closure(account: dict, request: dict, review: dict, event: dict) -> None:
    """Persist canonical closure while preserving degraded evidence semantics."""
    market_date = str(event.get("market_date") or "")
    if not market_date:
        return
    review_scope = str(review.get("review_scope") or "").strip().upper()
    data_time = review.get("data_time") if isinstance(review.get("data_time"), dict) else {}
    reviewed_at = parse_time(
        review.get("reviewed_at_beijing")
        or event.get("reviewed_at_beijing")
        or event.get("updated_at_beijing")
    )
    legal_close_boundary = parse_time(f"{market_date}T15:00:00+08:00")
    if (
        review_scope not in {"FULL_DAY", "FULL_TRADING_DAY"}
        or reviewed_at is None
        or legal_close_boundary is None
        or reviewed_at < legal_close_boundary
    ):
        return
    closure_path = ROOT / "data" / "state" / f"close_review_closure_{market_date}.json"
    snapshot = review.get("data_time") or {}
    binding = event.get("presentation_binding") if isinstance(event.get("presentation_binding"), dict) else {}
    # The review event is the single completion owner.  Persist the REPORT
    # handoff from that same event so a generated review cannot exist without
    # a durable, request-bound delivery request.  notification_center remains
    # the only sender; this projection only records the immutable handoff.
    task_run_id = str(binding.get("task_run_id") or "").strip()
    full_content = str(binding.get("full_content") or "")
    report_id = f"etf_trade_review:{task_run_id}" if task_run_id else ""
    content_hash = hashlib.sha256(full_content.encode("utf-8")).hexdigest() if full_content else ""
    if task_run_id and full_content:
        report_path = ROOT / "requests" / "report_delivery" / f"{report_id.replace(':', '__')}.json"
        report = {
            "schema_version": "1.0",
            "event_type": "REPORT_DELIVERY_REQUEST",
            "channel": "REPORT",
            "report_type": str(binding.get("report_type") or "ETF_TRADE_REVIEW"),
            "report_id": report_id,
            "request_id": str(event.get("request_id") or request.get("request_id") or ""),
            "task_id": str(binding.get("task_id") or "ETF交易复盘"),
            "task_run_id": task_run_id,
            "generated_at": str(event.get("reviewed_at_beijing") or event.get("updated_at_beijing") or ""),
            "effective_market_date": market_date,
            "source_actor": str(event.get("source") or "CHATGPT_SCHEDULED_TRADE_REVIEW_ACTOR"),
            "source_reference": f"canonical-review-completion:events/reviews/{market_date}.json",
            "title": "【ETF交易复盘】",
            "summary": "Canonical review completion; deliver the frozen report unchanged.",
            "full_content": full_content,
            "content_hash": content_hash,
            "idempotency_key": f"ETF_TRADE_REVIEW:{task_run_id}",
            "delivery_mode": "FULL_REPORT",
            "no_trade_authority": True,
        }
        if report_path.exists() and load_json(report_path) != report:
            raise RuntimeError("current review REPORT_DELIVERY_REQUEST identity/content mismatch")
        if not report_path.exists():
            atomic_json_write(report_path, report)
    canonical_equity_path = ROOT / "data" / "state" / "etf_strategy_equity.json"
    canonical_equity = load_json(canonical_equity_path) if canonical_equity_path.exists() else {}
    canonical_summary = canonical_equity.get("summary") if isinstance(canonical_equity.get("summary"), dict) else {}
    canonical_risk = (
        canonical_summary.get("current_strategy_return_pct_gross")
        if str(canonical_equity.get("replay_cutoff") or canonical_equity.get("as_of_transaction_date") or "") == market_date
        else None
    )
    review_known_net = review.get("etf_strategy_known_net") or {}
    closure = {
        "schema_version": "1.0", "market_date": market_date,
        "chain": ["market_close", "account", "formal_review", "archive", "experience", "dashboard", "risk"],
        "account_fact_updated_at": account.get("updated_at", ""),
        "close_snapshot": snapshot.get("close_snapshot") or review.get("close_snapshot", ""),
        "formal_review_path": f"events/reviews/{market_date}.json",
        "dashboard_path": "ETF当前状态_DASHBOARD.md", "archive_path": "ETF市场行情档案_2026.md",
        "experience_path": "ETF交易复盘与经验库_2026.md",
        "case_id": review.get("case_id") or "", "case_mode": review.get("case_mode") or "CONTINUATION_NO_NEW_CASE",
        "known_net_equity": review_known_net.get("known_net_strategy_equity") or canonical_summary.get("current_gross_strategy_equity"),
        "risk_rate_pct": review_known_net.get("etf_strategy_risk_rate_pct") if review_known_net.get("etf_strategy_risk_rate_pct") is not None else canonical_risk,
        # CLOSED means the canonical closure event was persisted.  Keep the
        # substantive evidence state separate so degraded discovery/evidence
        # cannot be mistaken for a complete business review.
        "status": "CLOSED",
        "review_evidence_status": (
            "COMPLETE"
            if (
                str(data_time.get("close_data_status") or "").upper() == "VERIFIED_SESSION_CLOSE"
                and bool(str(data_time.get("close_snapshot") or "").strip())
                and str(review.get("discovery_close_status") or "").upper() == "COMPLETED"
            )
            else "DEGRADED"
        ),
        # Business completion is independent from discovery coverage.  A
        # review can be a complete business handoff while its market-wide
        # evidence remains degraded or source-limited.
        "business_completion_status": (
            "COMPLETE"
            if (
                str(data_time.get("close_data_status") or "").upper() == "VERIFIED_SESSION_CLOSE"
                and bool(str(data_time.get("close_snapshot") or "").strip())
                and isinstance(review.get("account_close"), dict)
                and str(review.get("risk_permission") or "").strip()
                and str(review.get("opportunity_status") or "").strip()
                and isinstance(review.get("holding_actions"), dict)
                and str(review.get("capital_efficiency") or "").strip()
                and str(review.get("action") or review.get("amount_action") or "").strip()
            )
            else "DEGRADED"
        ),
        "reviewed_at_beijing": event.get("reviewed_at_beijing", ""),
        "request_id": request.get("request_id", ""),
        "note": "Formal post-close review is canonicalized from the request-scoped review payload; no trade or permission is inferred.",
    }
    prior = load_json(closure_path) if closure_path.exists() else {}
    if prior != closure:
        atomic_json_write(closure_path, closure)
    current_path = ROOT / "data" / "state" / "CURRENT.json"
    if current_path.exists():
        current = load_json(current_path)
        current["close_review_closure"] = {
            "status": "CLOSED", "market_date": market_date,
            "path": str(closure_path.relative_to(ROOT)).replace("\\", "/"),
            "formal_review_path": f"events/reviews/{market_date}.json", "case_id": closure.get("case_id", ""),
        }
        atomic_json_write(current_path, current)


def execution_attribution(trade: dict, linked_decision_id: str) -> dict:
    try:
        from decision_trade_link import resolve_link
        resolved_id, _decision, resolution = resolve_link(ROOT, trade, linked_decision_id)
        if resolution == "CORRECTION_CONFLICT":
            return {"status": "CORRECTION_CONFLICT"}
        if resolved_id:
            return {"status": "READY", "decision_id": resolved_id, "resolution": resolution}
    except Exception:
        pass
    if not linked_decision_id:
        return {"status": "NO_LINKED_DECISION" if is_confirmed_independent_trade(trade)
                else "PENDING_DECISION_REFERENCE"}
    path = ROOT / "events/decisions" / f"{linked_decision_id}.json"
    if not path.exists():
        return {"status": "LINKED_DECISION_NOT_FOUND"}
    decision = load_json(path)
    try:
        from decision_trade_link import decision_price_for_trade
    except ModuleNotFoundError:
        from scripts.decision_trade_link import decision_price_for_trade
    # Attribute price only to the actual traded object/action.  candidate_code
    # may describe a simultaneous observation or new opportunity.
    dprice = safe_float(decision_price_for_trade(decision, trade, ROOT))
    eprice = safe_float(trade.get("price"))
    diff_pct = pct(eprice, dprice) if dprice not in (None, 0.0) and eprice is not None else None
    side = str(trade.get("side") or "").upper()
    is_buy = side in {"BUY", "B", "买", "买入"} or "买" in side
    is_sell = side in {"SELL", "S", "卖", "卖出"} or "卖" in side
    adverse = diff_pct if is_buy else (-diff_pct if is_sell and diff_pct is not None else None)
    dt0 = parse_time(decision.get("decision_effective_at_beijing") or decision.get("issued_at_beijing") or decision.get("decision_time_beijing"))
    dt1 = parse_time(trade.get("confirmed_at_beijing"))
    delay = round((dt1 - dt0).total_seconds(), 1) if dt0 and dt1 else None
    ordering = str(decision.get("decision_effective_ordering") or "").upper()
    timing_quality = str(decision.get("timing_quality") or "").upper()
    bounded_before_execution = ordering == "BEFORE_EXECUTION" and timing_quality in {"USER_CONFIRMED_BOUNDED", "USER_CONFIRMED"}
    candidate_code = str(decision.get("candidate_code") or "").strip()
    hypothesis_id = decision.get("hypothesis_id") if candidate_code and candidate_code == str(trade.get("code") or "").strip() else None
    return {"status": "READY" if dprice is not None and eprice is not None and (delay is None or delay >= 0 or bounded_before_execution) else "PARTIAL", "decision_id": linked_decision_id, "hypothesis_id": hypothesis_id, "decision_price": dprice, "execution_price": eprice, "execution_price_vs_decision_pct": diff_pct, "adverse_execution_cost_pct": adverse, "decision_to_execution_seconds": delay if delay is None or delay >= 0 else None, "decision_effective_ordering": decision.get("decision_effective_ordering"), "timing_quality": decision.get("timing_quality"), "timing_status": "EXACT" if delay is not None and delay >= 0 else "BOUNDED_BEFORE_EXECUTION" if bounded_before_execution else "UNAVAILABLE", "method_note": "正的adverse_execution_cost_pct表示相对正式决策价格出现不利执行偏差；买入价更高或卖出价更低均为正。该指标分离判断质量与执行质量，不改变交易权限。"}



def _trade_idempotency_key(trade: dict, confirmed_at: str) -> str:
    explicit = str(trade.get("idempotency_key") or "").strip()
    if explicit:
        return explicit
    broker_id = str(trade.get("broker_execution_id") or "").strip()
    if broker_id:
        return "broker-execution:" + broker_id
    execution_time = str(
        trade.get("executed_at_beijing")
        or trade.get("executed_at")
        or trade.get("trade_time_beijing")
        or trade.get("trade_time")
        or confirmed_at
    ).strip()
    return "|".join(str(trade.get(key) or "") for key in ("code", "side", "quantity", "price")) + "|" + execution_time


def _broker_execution_id(trade: dict) -> str:
    return str(trade.get("broker_execution_id") or "").strip()


def _compatible_broker_ids(left: dict, right: dict) -> bool:
    a, b = _broker_execution_id(left), _broker_execution_id(right)
    return not (a and b and a != b)


def _broker_fill_identity(trade: dict) -> tuple | None:
    """Exact fill identity, independent of the screenshot's local event ID."""
    from decimal import Decimal, InvalidOperation

    code = str(trade.get("code") or "").strip()
    side = str(trade.get("side") or "").strip().upper()
    side = {"B": "BUY", "买": "BUY", "买入": "BUY", "S": "SELL", "卖": "SELL", "卖出": "SELL"}.get(side, side)
    executed_at = (
        trade.get("executed_at_beijing") or trade.get("executed_at")
        or trade.get("trade_time_beijing") or trade.get("trade_time")
    )
    timestamp = parse_time(str(executed_at)) if executed_at else None
    if not re.fullmatch(r"\d{6}", code) or side not in {"BUY", "SELL"} or timestamp is None:
        return None
    try:
        qty, price = (Decimal(str(trade.get(key))) for key in ("quantity", "price"))
    except InvalidOperation:
        return None
    if not all(value.is_finite() and value > 0 for value in (qty, price)):
        return None
    return (code, side, qty, price, timestamp)


def resolve_published_broker_fill(trade: dict, events) -> str:
    """Require an exact active fill or verified aggregate-to-components receipt on the published tree."""
    from trade_representation_overlap import canonical_alias
    events=list(events)
    alias=canonical_alias(ROOT,trade,events)
    if alias:return alias
    event_id = str(trade.get("event_id") or "").strip()
    identity = _broker_fill_identity(trade)
    matches = []
    for event in events:
        if str(event.get("execution_status") or "").upper() != "EXECUTED":
            continue
        canonical_id = str(event.get("event_id") or "").strip()
        if not canonical_id:
            continue
        same_fill = (identity is not None and _broker_fill_identity(event) == identity
                     and _compatible_broker_ids(trade, event))
        if canonical_id == event_id:
            if not same_fill:
                raise ValueError(f"confirmed trade payload conflicts with event ID: {event_id}")
            return canonical_id
        if same_fill:
            matches.append(canonical_id)
    if len(matches) != 1:
        raise ValueError(f"confirmed trade requires one exact active fill: {event_id or identity}; matches={matches}")
    return matches[0]


def _find_existing_trade(trade: dict, confirmed_at: str, key: str) -> dict | None:
    directory = ROOT / "events" / "trades"
    candidates = []
    identity = _broker_fill_identity(trade)
    incoming_id = str(trade.get("event_id") or "").strip()
    for path in sorted(directory.glob("*.json")) if directory.exists() else []:
        try:
            prior = load_json(path)
        except (OSError, ValueError):
            continue
        if str(prior.get("execution_status") or "").upper() == "SUPERSEDED":
            continue
        same_key = bool(key and prior.get("idempotency_key") == key)
        same_id = bool(incoming_id and str(prior.get("event_id") or "").strip() == incoming_id)
        previous = _broker_fill_identity(prior)
        if same_key or same_id:
            if not _compatible_broker_ids(trade, prior) or (identity and previous and identity != previous):
                raise ValueError("trade identity conflicts with canonical fill")
            return prior
        if not _compatible_broker_ids(trade, prior):
            continue
        if identity and previous == identity:
            if _broker_execution_id(trade) and not _broker_execution_id(prior):
                raise ValueError("broker execution ID cannot be reconciled to an unnumbered prior fill")
            candidates.append(prior)
        elif not identity:
            core = all(str(prior.get(k) or "") == str(trade.get(k) or "") for k in ("code", "side", "quantity", "price"))
            if core and str(prior.get("confirmed_at_beijing") or "") == str(confirmed_at):
                candidates.append(prior)
    if len(candidates) > 1:
        raise ValueError("ambiguous broker fill; provide a unique broker execution ID")
    return candidates[0] if candidates else None


def _completion_link_for_trade_reference(trade: dict) -> str:
    """Resolve a user-facing Formal Decision reference to its canonical completion.

    Broker screenshots often contain the stable task name/time but not the
    platform decision UUID.  Resolve only against an existing, immutable
    ETF正式决策 completion whose content names the traded code and contains a
    Trial recommendation.  This is attribution/projection only; it grants no
    trading authority.
    """
    references = [
        str(trade.get("formal_decision_reference") or "").strip(),
        str(trade.get("decision_reference") or "").strip(),
        str(trade.get("linked_decision_reference") or "").strip(),
    ]
    linked_refs = trade.get("linked_formal_decisions")
    if isinstance(linked_refs, list):
        references.extend(str(item or "").strip() for item in linked_refs)
    from decision_trade_link import _completion_identity_and_time, _time, completion_action_matches
    reference_times = {m.group(1) + " " + m.group(2) for item in references if item
                       for m in [re.search(r"(20\d{2}-\d{2}-\d{2})\s+(\d{2}:\d{2})", item)] if m}
    if len(reference_times) != 1:
        return ""
    code = str(trade.get("code") or trade.get("security_code") or "").strip()
    if not code:
        return ""
    completion_dir = ROOT / "requests" / "live_snapshot"
    matches = []
    cited_time = next(iter(reference_times))
    for path in sorted(completion_dir.glob("*__scheduled_review_completion.json")) if completion_dir.exists() else []:
        try:
            completion = load_json(path)
        except (OSError, ValueError, TypeError):
            continue
        if str(completion.get("task_name") or completion.get("task_id") or "").strip() not in {"ETF正式决策", "6adb5dbc116c819185f9c6ab45630baa"}:
            continue
        if str(completion.get("report_type") or "").upper() != "ETF_FORMAL_DECISION":
            continue
        # Older valid completions may omit request_id/requested_at; the
        # immutable completion filename still carries both identities.
        request_id = str(completion.get("request_id") or path.name.removesuffix("__scheduled_review_completion.json")).strip()
        requested = str(completion.get("requested_at_beijing") or "")
        if not requested:
            stamp = re.search(r"(20\d{2}-?\d{2}-?\d{2})[-T](\d{6})", path.name)
            if stamp:
                raw = stamp.group(2)
                day = stamp.group(1).replace("-", "")
                requested = f"{day[:4]}-{day[4:6]}-{day[6:]}T{raw[:2]}:{raw[2:4]}:{raw[4:]}+08:00"
        content = str(completion.get("final_content") or (completion.get("presentation_binding") or {}).get("full_content") or "")
        if not request_id or code not in content:
            continue
        # The exact frozen heading may name the prior market date, while the
        # immutable request identity/cutoff is the decision's actual time.
        # Match the citation; retain the actual completion time for PIT.
        heading = re.search(r"^\s*【ETF正式决策】\s*(20\d{2}-\d{2}-\d{2} \d{2}:\d{2})", content)
        if not (heading and heading.group(1) == cited_time) and not requested.startswith(cited_time.replace(" ", "T")):
            continue
        _, completion_at = _completion_identity_and_time(path, completion)
        executed_at = _time(trade.get("executed_at_beijing") or trade.get("executed_at") or trade.get("confirmed_at_beijing"))
        if executed_at and (not completion_at or completion_at >= executed_at):
            continue
        buy_side = str(trade.get("side") or "").upper() in {"BUY", "B", "买", "买入"}
        action_tokens = (
            ("Trial", "Confirm", "新增部署", "买入")
            if buy_side
            else ("减持", "退出", "释放", "卖出", "降低风险")
        )
        if not any(token in content for token in action_tokens) or not completion_action_matches(content, trade):
            continue
        matches.append(request_id)
    return "FORMAL_COMPLETION:" + matches[0] if len(matches) == 1 else ""


def resolve_trade_linked_decision_id(
    trade: dict,
    decision_id: str = "",
    existing_linked_decision_id: str = "",
) -> str:
    """Resolve and persist the strongest available decision association."""
    has_reference = any(
        str(trade.get(field) or "").strip()
        for field in ("formal_decision_reference", "decision_reference", "linked_decision_reference")
    ) or isinstance(trade.get("linked_formal_decisions"), list) and bool(trade.get("linked_formal_decisions"))
    completion_link = _completion_link_for_trade_reference(trade)
    if has_reference:
        if completion_link:
            return completion_link
        # A machine-provided explicit completion identity is stronger than a
        # human label, but an older persisted association cannot be guessed.
        explicit = str(trade.get("linked_decision_id") or "").strip()
        if explicit.startswith("FORMAL_COMPLETION:") and not trade.get("code"):
            # Legacy callers that only pass identities do not have trade facts
            # yet; the actual event writer's PIT gate validates the association.
            return explicit
        # A supplied reference is authoritative for attribution intent. If it
        # cannot be resolved to one immutable current completion, fail closed;
        # never retain or invent an older decision association.
        return completion_link
    stamp=str(trade.get("executed_at_beijing") or trade.get("executed_at") or trade.get("confirmed_at_beijing") or "")[:10]
    for value in (
        existing_linked_decision_id,
        trade.get("linked_decision_id"),
        trade.get("decision_id"),
        decision_id,
    ):
        resolved = str(value or "").strip()
        if resolved:
            if stamp > "2026-12-25" and trade.get("code"):
                from decision_trade_link import resolve_link
                return str(resolve_link(ROOT,trade,resolved)[0] or "")
            return resolved
    if stamp > "2026-12-25":
        return ""
    try:
        from decision_trade_link import resolve_link
        resolved, _decision, resolution = resolve_link(ROOT, trade, "")
        if resolved and resolution in {
            "EXPLICIT_PIT_VALID",
            "EXPLICIT_ASYNC_CANONICALIZATION",
            "CANONICAL_CORRECTION",
            "CANONICAL_COMPLETION_PIT_MATCH",
            "AUTO_PRIOR_MATCH",
        }:
            return str(resolved).strip()
    except Exception:
        # The downstream execution-quality hard gate remains the safety net.
        pass
    return ""

def _latest_trade_event_id() -> str:
    directory = ROOT / "events" / "trades"
    candidates = []
    for path in sorted(directory.glob("*.json")) if directory.exists() else []:
        try:
            event = load_json(path)
        except Exception:
            continue
        event_id = str(event.get("event_id") or "")
        if event_id and str(event.get("execution_status") or "").upper()!="SUPERSEDED":
            candidates.append((str(event.get("confirmed_at_beijing") or ""), event_id))
    return max(candidates)[1] if candidates else ""



def _account_change_events(prior: dict, current: dict, request: dict, trade: dict | list[dict] | None) -> list[dict]:
    """Record observable account deltas and reconcile each against exact confirmed trade mechanics."""
    prior_positions = {str(x.get("code")): x for x in (prior.get("positions") or []) if x.get("code")}
    current_positions = {str(x.get("code")): x for x in (current.get("positions") or []) if x.get("code")}
    trades = trade if isinstance(trade, list) else ([trade] if isinstance(trade, dict) else [])
    by_code: dict[str, list[dict]] = {}
    for item in trades:
        by_code.setdefault(str(item.get('code') or ""), []).append(item)
    codes = sorted(set(prior_positions) | set(current_positions))
    event_type = str(request.get("account_change_event_type") or "").strip() or (
        "USER_REPORTED_TRADE" if trades else "BROKER_SCREENSHOT_CHANGE"
    )
    events: list[dict] = []
    for code in codes:
        before = safe_float(prior_positions.get(code, {}).get("quantity")) or 0.0
        after = safe_float(current_positions.get(code, {}).get("quantity")) or 0.0
        delta = round(after - before, 8)
        if delta == 0:
            continue
        row = current_positions.get(code) or prior_positions.get(code) or {}
        matching_trade = None
        for candidate in by_code.get(code, []):
            side = str(candidate.get("side") or "").upper()
            quantity = safe_float(candidate.get("quantity"))
            direction_matches = (delta > 0 and side in {"BUY", "B", "买入", "买"}) or (delta < 0 and side in {"SELL", "S", "卖出", "卖"})
            if quantity is not None and abs(abs(delta) - quantity) < 1e-8 and direction_matches:
                matching_trade = candidate
                break
        explained = matching_trade is not None
        known_ipo = _is_known_ipo_registration(current, code, delta, after)
        event_time = str((matching_trade or {}).get("confirmed_at_beijing") or current.get("updated_at") or "")
        key_body = {"event_type": event_type, "code": code, "delta": delta, "event_time": event_time}
        key = "account_change_" + hashlib.sha256(json.dumps(key_body, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:20]
        events.append({
            "event_id": key, "idempotency_key": key, "event_type": event_type,
            "event_time": event_time, "object": display_name(row),
            "code": code, "quantity_before": before, "quantity_after": after,
            "quantity_delta": delta,
            "change_summary": ("买入/新增持仓" if delta > 0 else "卖出/减少持仓"),
            "reconciliation_status": (
                "RECONCILED_BY_CONFIRMED_TRADE" if explained
                else "RECONCILED_BY_KNOWN_IPO_REGISTRATION" if known_ipo
                else "UNRECONCILED_ACCOUNT_CHANGE"
            ),
            "source": str(current.get("source") or request.get("source") or "USER_CONFIRMED"),
            "read_only": True,
        })
    batch_event_time = next(
        (str(item.get("confirmed_at_beijing") or item.get("executed_at") or "") for item in trades
         if item.get("confirmed_at_beijing") or item.get("executed_at")),
        str(current.get("updated_at") or ""),
    )
    for field in ("cash", "total_asset"):
        before = safe_float(prior.get(field))
        after = safe_float(current.get(field))
        if before is None or after is None or abs(after - before) < 0.005:
            continue
        key_body = {"event_type": event_type, "field": field, "delta": round(after - before, 2), "event_time": batch_event_time}
        key = "account_change_" + hashlib.sha256(json.dumps(key_body, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:20]
        events.append({
            "event_id": key, "idempotency_key": key, "event_type": event_type,
            "event_time": batch_event_time, "object": field, "change_summary": f"{field}变化 {after - before:+.2f}",
            "amount_before": before, "amount_after": after, "amount_delta": round(after - before, 2),
            "reconciliation_status": "RECONCILED_BY_CONFIRMED_TRADE" if trades else "UNRECONCILED_ACCOUNT_CHANGE",
            "source": str(current.get("source") or request.get("source") or "USER_CONFIRMED"),
            "read_only": True,
        })
    return events


def _is_known_ipo_registration(account: dict, code: str, delta: float, after: float) -> bool:
    """Attribute a new position to one exact settled IPO obligation."""
    if delta <= 0 or after <= 0:
        return False
    positions = [p for p in account.get("positions") or [] if str(p.get("code") or "") == code]
    obligations = [
        o for o in account.get("settlement_obligations") or []
        if str(o.get("status") or "").upper() == "SETTLED"
        and str(o.get("obligation_type") or "").upper() == "IPO_ALLOTMENT_PAYMENT"
        and str(o.get("security_code") or "") == code
    ]
    if len(positions) != 1 or len(obligations) != 1:
        return False
    position, obligation = positions[0], obligations[0]
    quantity = safe_float(position.get("quantity"))
    price = safe_float(obligation.get("subscription_price"))
    cost = safe_float(position.get("cost"))
    required_cash = safe_float(obligation.get("required_cash"))
    if None in (quantity, price, cost, required_cash):
        return False
    return (
        abs(quantity - after) <= 1e-8
        and price > 0
        and abs(cost - price) <= max(0.01, price * 0.0001)
        and abs(required_cash - after * price) <= 0.01
    )


def _reconcile_known_ipo_events(account: dict) -> None:
    """Upgrade matching historical deltas without re-emitting notifications."""
    for event in account.get("account_change_events_after_confirmed_at") or []:
        if str(event.get("reconciliation_status") or "").upper() != "UNRECONCILED_ACCOUNT_CHANGE":
            continue
        code = str(event.get("code") or "").strip()
        delta = safe_float(event.get("quantity_delta"))
        after = safe_float(event.get("quantity_after"))
        if code and delta is not None and after is not None and _is_known_ipo_registration(account, code, delta, after):
            event["reconciliation_status"] = "RECONCILED_BY_KNOWN_IPO_REGISTRATION"


def _apply_trade_to_account(prior: dict, trade: dict) -> dict:
    """Safely carry a user-confirmed trade into the account fact when no screenshot is supplied."""
    account = json.loads(json.dumps(prior))
    account.setdefault("positions", [])
    code = str(trade.get("code") or "")
    side = str(trade.get("side") or "").upper()
    qty = safe_float(trade.get("quantity"))
    amount = safe_float(trade.get("amount"))
    if amount is None:
        price = safe_float(trade.get("price"))
        amount = round(price * qty, 6) if price is not None else None
    if not code or qty is None or qty <= 0 or amount is None:
        return account
    sign = 1 if side in {"BUY", "B", "买入", "买"} else -1 if side in {"SELL", "S", "卖出", "卖"} else 0
    if sign == 0:
        return account
    position = next((p for p in account["positions"] if str(p.get("code")) == code), None)
    if position is None:
        if sign < 0:
            return account
        position = {"asset_type": trade.get("asset_type") or "ETF", "name": trade.get("name") or code, "code": code, "quantity": 0, "cost": safe_float(trade.get("price")) or 0, "last_price": safe_float(trade.get("price")) or 0, "market_value": 0, "holding_pnl": 0, "holding_pnl_pct": 0}
        account["positions"].append(position)
    before = safe_float(position.get("quantity")) or 0.0
    after = before + sign * qty
    if after < -1e-8:
        raise ValueError(f"confirmed sale exceeds known position: {code}; provide complete holdings")
    position["quantity"] = int(after) if abs(after - round(after)) < 1e-8 else after
    if sign < 0 and after <= 1e-8:
        # A fully executed exit must not leave an impossible residual
        # available quantity. Partial sells retain existing semantics.
        position["quantity"] = 0
        position["available_quantity"] = 0
    elif sign < 0 and position.get("available_quantity") is not None:
        available = safe_float(position.get("available_quantity"))
        if available is not None:
            position["available_quantity"] = max(0, min(after, available - qty))
    if sign > 0 and position.get("cost") in (None, 0, 0.0):
        position["cost"] = safe_float(trade.get("price")) or position.get("cost") or 0
    if position.get("last_price") in (None, 0, 0.0):
        position["last_price"] = safe_float(trade.get("price")) or 0
    position["market_value"] = round(float(position.get("last_price") or 0) * float(position["quantity"]), 2)
    cash_delta = -sign * amount
    account["cash"] = round((safe_float(account.get("cash")) or 0) + cash_delta, 2)
    if account.get("total_asset") is not None:
        account["total_asset"] = round((safe_float(account.get("total_asset")) or 0) + cash_delta, 2)
    account["updated_at"] = str(trade.get("confirmed_at_beijing") or account.get("updated_at") or datetime.now(SHANGHAI).isoformat(timespec="seconds"))
    account["last_confirmed_market_date"] = account["updated_at"][:10]
    account["status"] = "VALID"
    account["source"] = str(trade.get("source") or "USER_REPORTED_TRADE_CONFIRMED")
    account["validity_mode"] = "EVENT_DRIVEN_TRADE_CONFIRMED"
    return account




def _explicit_case_ids_from_text(value: object) -> list[str]:
    """Return CASE ids in one canonical form, including legacy date spelling."""
    matches = re.findall(r"CASE-(\d{4}-\d{2}-\d{2}|\d{8})-(\d{2})(?!\d)", str(value or ""))
    return sorted({f"CASE-{date_part.replace('-', '')}-{ordinal}" for date_part, ordinal in matches})


def _review_case_ids_for_trade(event: dict) -> list[str]:
    """Read only existing formal review mappings; never create a CASE mapping."""
    event_id = str(event.get("event_id") or "").strip()
    if not event_id:
        return []
    audited=audited_item(ROOT,event)
    if audited:
        return [x["case_id"] for x in audited.get("case_allocations",[])]
    found = set()
    review_dir = ROOT / "events" / "reviews"
    for path in sorted(review_dir.glob("*.json")) if review_dir.exists() else []:
        try:
            payload = load_json(path)
        except (OSError, ValueError, TypeError):
            continue

        def walk(value):
            if isinstance(value, dict):
                if str(value.get("trade_event_id") or "").strip() == event_id:
                    case_id = str(value.get("case_id") or "").strip()
                    if case_id:
                        found.add(case_id)
                for child in value.values():
                    walk(child)
            elif isinstance(value, list):
                for child in value:
                    walk(child)

        walk(payload)
    return sorted(found)


def _case_ids_from_existing_experience_for_trade(event: dict, text: str, table_start: int, table_end: int) -> list[str]:
    """Recover an already documented CASE owner using exact immutable trade facts."""
    event_id = str(event.get("event_id") or "").strip()
    code = str(event.get("code") or "").strip()
    name = str(event.get("name") or "").strip()
    side = str(event.get("side") or "").upper()
    side_cn = "买入" if side in {"BUY", "B", "买入", "买"} else "卖出" if side in {"SELL", "S", "卖出", "卖"} else side
    qty = int(float(event.get("quantity") or 0))
    price = float(event.get("price") or 0)
    confirmed_at = str(
        event.get("executed_at_beijing")
        or event.get("executed_at")
        or event.get("trade_time")
        or event.get("confirmed_at_beijing")
        or ""
    )
    trade_date = confirmed_at[:10]
    date_time_tokens = set()
    if len(confirmed_at) >= 19 and confirmed_at[5:7].isdigit() and confirmed_at[8:10].isdigit():
        month = str(int(confirmed_at[5:7]))
        day = str(int(confirmed_at[8:10]))
        clock = confirmed_at[11:19]
        date_time_tokens.update({f"{month}月{day}日{clock}", f"{confirmed_at[5:7]}月{confirmed_at[8:10]}日{clock}", f"{trade_date} {clock}"})
    elif trade_date:
        date_time_tokens.add(trade_date)
    marker = f"TRADE_EVENT:{event_id}" if event_id else ""
    old_case_ids = []
    # Search the full formal document for an exact immutable event marker.
    # The managed transaction table may be split from CASE headings by the
    # document writer, so the caller-provided table slice is not authoritative
    # for locating an explicitly marked transaction row.
    if marker:
        for line in text.splitlines():
            if marker in line and not case_ownership_excludes_auto_mapping(line):
                old_case_ids.extend(_explicit_case_ids_from_text(line))
    table_text = text[table_start:table_end]
    for line in table_text.splitlines():
        if case_ownership_excludes_auto_mapping(line):
            continue
        if (marker and marker in line) or (
            trade_date and f"|{trade_date} " in line and f"|{code}|" in line
            and f"|{side_cn}|" in line and f"|{qty:,}|" in line and f"|{price:.3f}|" in line
        ):
            old_case_ids.extend(_explicit_case_ids_from_text(line))

    # The CASE section is a human-maintained formal owner record.  Consume it
    # only when it contains either the exact event marker/linked decision, or
    # all immutable trade facts; code/date alone is intentionally insufficient.
    linked = str(event.get("linked_decision_id") or "").strip()
    heading = re.compile(r"^###\s+.*?(CASE-\d{8}-\d{2}).*?$", re.MULTILINE)
    matches = list(heading.finditer(text))
    found = set()
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        section = text[match.start():end]
        exact_identity = (
            (code and code in section or name and name in section)
            and side_cn and side_cn in section
            and (f"{qty:,}" in section or str(qty) in section)
            and f"{price:.3f}" in section
            and any(token in section for token in date_time_tokens)
        )
        if (marker and marker in section) or (linked and linked in section and code in section) or exact_identity:
            found.update(_explicit_case_ids_from_text(match.group(1)))
    # An exact TRADE_EVENT row is the strongest existing ownership evidence.
    # The transaction table can sit between CASE headings, so scanning the
    # surrounding section may otherwise attribute the same event to a prior
    # CASE block. Preserve the exact row owner and do not widen it by section.
    if old_case_ids:
        return sorted(set(old_case_ids))
    resolved = sorted(set(old_case_ids) | found)
    if len(resolved) > 1:
        raise ValueError(
            f"conflicting existing CASE ownership for {event_id or code}: {resolved}"
        )
    # A continuation transaction may be the first row whose CASE marker is
    # missing even though an earlier confirmed transaction for the same
    # security already established the lifecycle owner. Recover only the
    # latest prior row's unique CASE; conflicting owners remain unresolved.
    if trade_date > "2026-12-25":
        return resolved
    prior_rows: list[tuple[str, set[str]]] = []
    for line in table_text.splitlines():
        if not is_transaction_index_row(line) or "TRADE_EVENT:" not in line or case_ownership_is_pending(line):
            continue
        columns = [part.strip() for part in line.strip().strip("|").split("|")]
        if len(columns) < 10 or columns[2] != code or columns[0][:10] >= trade_date:
            continue
        case_ids = set(_explicit_case_ids_from_text(columns[9]))
        if case_ids:
            prior_rows.append((columns[0][:10], case_ids))
    if prior_rows:
        latest_date = max(item[0] for item in prior_rows)
        latest_cases = set().union(*(item[1] for item in prior_rows if item[0] == latest_date))
        if len(latest_cases) == 1:
            return sorted(latest_cases)
    return resolved


def _case_ids_for_transaction_projection(event: dict, text: str, table_start: int, table_end: int) -> list[str]:
    """Resolve CASE ownership with strong facts first and no guessing."""
    event_id = str(event.get("event_id") or "").strip()
    # Historical FACT_ENRICHMENT_ONLY replay may preserve an exact CASE
    # already documented on the economic row. This older formal PIT ownership
    # must not be erased by later adoption-time ineligibility metadata.
    # Ordinary events keep terminal-review precedence below.
    if (
        bool(event.get("historical_backfill"))
        and str(event.get("replay_semantics") or "").upper() == "FACT_ENRICHMENT_ONLY"
    ):
        preserved = _case_ids_from_existing_experience_for_trade(
            event, text, table_start, table_end
        )
        if preserved:
            return preserved
    event_date = str(
        event.get("execution_date")
        or event.get("executed_at_beijing")
        or event.get("executed_at")
        or event.get("trade_time")
        or event.get("confirmed_at_beijing")
        or ""
    )[:10]
    if event_id and event_date:
        terminal_path = ROOT / "events" / "reviews" / f"{event_date}.json"
        if terminal_path.exists():
            try:
                from review_prerequisite_lifecycle import is_valid_unrecoverable_review_event
                terminal_review = json.loads(terminal_path.read_text(encoding="utf-8"))
                if is_valid_unrecoverable_review_event(terminal_review, event_id):
                    # An unrecoverable review is a canonical terminal lifecycle
                    # fact, not a normal CASE owner.  Do not project a stale
                    # CASE from an older transaction-index row.
                    return []
            except (OSError, ValueError, TypeError, ImportError):
                pass
    review_ids = _review_case_ids_for_trade(event)
    if review_ids:
        return review_ids
    trade_date=str(event.get("executed_at_beijing") or event.get("executed_at") or "")[:10]
    if trade_date>"2026-12-25":
        # Preserve an existing immutable owner row, or a single quantity-proven
        # open CASE only; never use a nearest older same-security case.
        marker=f"TRADE_EVENT:{event.get('event_id')}"
        for row in text.splitlines():
            if marker in row and not case_ownership_excludes_auto_mapping(row):
                owners=_explicit_case_ids_from_text(row.split("|")[10])
                if owners:return sorted(set(owners))
        from decision_trade_link import resolve_link
        if not resolve_link(ROOT,event,str(event.get("linked_decision_id") or ""))[0]:return []
        owner=exact_prior_case_owner(ROOT,event,text)
        return [owner] if owner else []
    # A current broker-confirmed trade explicitly linked to the formal decision
    # must not be re-attributed by scanning historical CASE prose. Historical
    # code/quantity matches can belong to different lifecycle CASEs and turn a
    # new execution into a false ownership conflict. Trial CASE creation remains
    # handled by _ensure_executed_trial_case_owner below.
    if str(event.get("linked_decision_id") or "").strip():
        return []
    return _case_ids_from_existing_experience_for_trade(event, text, table_start, table_end)


def _ensure_executed_trial_case_owner(event: dict, text: str) -> tuple[str, str]:
    """Create a deterministic CASE owner for an executed Trial with explicit decision linkage.

    This is an identity projection, not a trading decision. It only applies to
    confirmed EXECUTED Trial events with an explicit formal-decision link.
    """
    if str(event.get("execution_status") or "").upper() != "EXECUTED":
        return "", text
    event_date=str(event.get("execution_date") or event.get("executed_at_beijing") or event.get("executed_at") or "")[:10]
    exit_only=event_date>"2026-12-25" and str(event.get("side") or "").upper()=="SELL"
    if not exit_only and str(event.get("lifecycle") or "").strip().upper() != "TRIAL":
        return "", text
    linked = str(event.get("linked_decision_id") or "").strip()
    if not linked or not linked.upper().startswith(("FORMAL_COMPLETION:", "FORMAL-")):
        return "", text
    event_id = str(event.get("event_id") or "").strip()
    code = str(event.get("code") or "").strip()
    if not event_id or not code:
        return "", text
    if not exit_only and str(event.get("side") or "").strip().upper() not in {"BUY", "B", "买入"}:
        return "", text
    # A transaction-index mention elsewhere is not proof of CASE ownership.
    # Require the exact opening trade ID inside that CASE's own detail.
    headings = list(re.finditer(r"^### 2\.(\d+) (CASE-\d{8}-\d{2})[:：]", text, re.MULTILINE))
    exact_event_line = re.compile(rf"^- 成交事件：{re.escape(event_id)}\s*$", re.MULTILINE)
    owners = set()
    for index, match in enumerate(headings):
        next_section = re.search(r"^#{2,3} ", text[match.end():], re.MULTILINE)
        stop = match.end() + next_section.start() if next_section else len(text)
        if exact_event_line.search(text, match.end(), stop):
            owners.add(match.group(2))
    if len(owners) > 1:
        raise ValueError(f"conflicting CASE detail ownership for {event_id}: {sorted(owners)}")
    if owners:
        return next(iter(owners)), text
    event_date = str(event.get("execution_date") or event.get("executed_at_beijing") or event.get("executed_at") or event.get("trade_time") or "")[:10]
    if not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", event_date):
        return "", text
    if event_date > "2026-12-25":
        from decision_trade_link import resolve_link
        if not resolve_link(ROOT,event,linked)[0]:
            return "",text
    # Do not generate a second owner for a formally ineligible trade.
    terminal_path = ROOT / "events" / "reviews" / f"{event_date}.json"
    if terminal_path.exists():
        from review_prerequisite_lifecycle import is_valid_unrecoverable_review_event
        if is_valid_unrecoverable_review_event(load_json(terminal_path), event_id):
            return "", text
    used = {int(match.group(1)) for case_id in _explicit_case_ids_from_text(text)
            if (match := re.fullmatch(rf"CASE-{event_date.replace('-', '')}-(\d{{2}})", case_id))}
    daily_ordinal = max(used, default=0) + 1
    if daily_ordinal > 99:
        raise ValueError(f"CASE identity capacity exhausted for {event_date}")
    case_id = f"CASE-{event_date.replace('-', '')}-{daily_ordinal:02d}"
    document_ordinal = max((int(match.group(1)) for match in headings), default=2) + 1
    title="已执行退出成交归属（原建仓CASE未独立确认）" if exit_only else "已执行Trial成交归属"
    body = (
        f"### 2.{document_ordinal} {case_id}：{title}（{code}）\n\n"
        f"- 成交事件：{event_id}\n- 关联正式决策：{linked}\n"
        "- 案例身份由已确认成交与显式正式决策关联生成；本节不新增交易判断。"
    )
    updated = upsert_managed_line(
        text, CASE_DETAILS_START, CASE_DETAILS_END, case_id, body,
        before_heading="## 3. 历史研究与专项回测",
    )
    return case_id, updated


def sync_trade_archive_projection(event: dict) -> None:
    """Refresh only the existing event-backed archive line."""
    event_id = str(event.get("event_id") or "")
    if not event_id:
        return
    archive_line = f"- {archive_trade_timing(event)}：{event.get('name')}（{event.get('code')}）{event.get('side')} {int(event.get('quantity') or 0):,}份/股，成交价{event.get('price')}，成交本金{float(event.get('amount') or 0):,.2f}元；来源：{event.get('source')}。"
    upsert_formal_line(ROOT, ARCHIVE.name, TRADE_START, TRADE_END, event_id, archive_line, before_heading="## 6. 历史Excel与专项数据来源")


def sync_experience_transaction_index(event: dict, *, fee_only: bool = False) -> None:
    """Upsert a confirmed trade into Experience §2.1 and keep its counts aligned.

    This is fact synchronization only. It never evaluates trade quality, changes
    lifecycle rules, or creates a trading action.
    """
    import re

    event_id = str(event.get("event_id") or "")
    if not event_id:
        return
    text = EXPERIENCE.read_text(encoding="utf-8")
    section_end = "\n### 2.2 银证转账与非交易现金流水"
    if section_end not in text:
        raise RuntimeError("experience transaction-index boundary missing")

    def normalize_index(current: str) -> str:
        start = current.index("|日期时间|标的|代码|动作|数量|成交价|成交本金|实际费用|资金发生额|归属/备注|")
        end = current.index(section_end, start)
        return current[:start] + normalize_transaction_index_notes(current[start:end]) + current[end:]

    # Legacy audit notes may have been placed between transaction rows. Keep
    # their text, but never append a new fill on the far side of such a note.
    text = normalize_index(text)
    marker = f"TRADE_EVENT:{event_id}"
    confirmed = str(event.get("confirmed_at_beijing") or "")
    execution_stamp = str(
        event.get("executed_at_beijing")
        or event.get("executed_at")
        or event.get("trade_time")
        or confirmed
    )
    dt = execution_stamp.replace("T", " ")[:19]
    code = str(event.get("code") or "")
    name = str(event.get("name") or code)
    name = re.sub(rf"（{re.escape(code)}）$", "", name).strip() if code else name
    side = str(event.get("side") or "").upper()
    side_cn = "买入" if side in {"BUY", "B", "买入", "买"} else "卖出" if side in {"SELL", "S", "卖出", "卖"} else side
    qty = int(float(event.get("quantity") or 0))
    price = float(event.get("price") or 0)
    gross = float(event.get("amount") or price * qty)
    # Older confirmed trade events use the canonical ``fee`` field while
    # correction-enriched events use ``fee_amount``.  Treat both as the same
    # trade-fact fee; a confirmed status still remains mandatory.
    fee = safe_float(event.get("fee_amount"))
    if fee is None:
        fee = safe_float(event.get("fee"))
    fee_status = str(event.get("fee_status") or "").upper()
    fee_confirmed = fee is not None and fee_status in {"CONFIRMED", "KNOWN", "FINAL"}
    fee_text = f"{fee:.2f}" if fee_confirmed else "待确认"
    if side_cn == "买入":
        cash = -(gross + (fee if fee_confirmed and fee is not None else 0))
    elif side_cn == "卖出":
        cash = gross - (fee if fee_confirmed and fee is not None else 0)
    else:
        cash = 0.0
    cash_text = f"{cash:,.2f}" if fee_confirmed else f"{cash:,.2f}（未含待确认费用）"
    if fee_only:
        header = "|日期时间|标的|代码|动作|数量|成交价|成交本金|实际费用|资金发生额|归属/备注|"
        start = text.index(header)
        end = text.index(section_end, start)
        rows = text[start:end].splitlines(keepends=True)
        matches = [i for i, row in enumerate(rows) if row.rstrip().endswith(f"<!-- {marker} -->")]
        if len(matches) != 1 or not fee_confirmed or side_cn not in {"买入", "卖出"}:
            raise RuntimeError("fee-only update requires one existing marked transaction row and a confirmed fee")
        index = matches[0]
        cells = rows[index].split("|")
        if (len(cells) != 12 or cells[1] != dt or cells[3:8] !=
                [code, side_cn, f"{qty:,}", f"{price:.3f}", f"{gross:,.2f}"]):
            raise RuntimeError("fee-only update transaction row does not match source execution")
        cells[8:10] = [fee_text, cash_text]
        rows[index] = "|".join(cells)
        table = "".join(rows)
        updated = text[:start] + table + text[end:]
        updated = _refresh_current_fee_projection(updated, start, start + len(table))
        write_formal_text_if_changed(ROOT, EXPERIENCE.name, updated)
        return
    lifecycle = str(event.get("lifecycle") or "").strip()
    if lifecycle in {"待确认", "UNKNOWN", "未提供"}:
        lifecycle = ""
    linked = str(event.get("linked_decision_id") or "").strip()
    # Preserve the strongest already-existing CASE ownership while rewriting
    # the managed transaction row.  This is projection-only: no CASE is created.
    table_header = "|日期时间|标的|代码|动作|数量|成交价|成交本金|实际费用|资金发生额|归属/备注|"
    projection_table_start = text.index(table_header)
    projection_table_end = text.index(section_end, projection_table_start)
    # Preserve a historical claim as audit text on replay. It is not an
    # existing owner and must not trigger creation of a new Trial CASE.
    pending_row = next((row for row in text[projection_table_start:projection_table_end].splitlines()
                        if f"<!-- {marker} -->" in row and case_ownership_is_pending(row)), "")
    audited=audited_item(ROOT,event)
    case_ids = ([x["case_id"] for x in audited.get("case_allocations",[])] if audited else
                _review_case_ids_for_trade(event) if pending_row else _case_ids_for_transaction_projection(
                    event, text, projection_table_start, projection_table_end))
    if not case_ids and not pending_row and not audited:
        generated_case_id, text = _ensure_executed_trial_case_owner(event, text)
        if generated_case_id:
            case_ids = [generated_case_id]
    note_parts = list(case_ids)
    if lifecycle:
        note_parts.append(lifecycle)
    if linked:
        note_parts.append(f"关联决策{linked}")
    note_parts.append("真实成交已执行")
    pending_remark = pending_row.split("|")[10].replace(f"<!-- {marker} -->", "").rstrip() if pending_row else ""
    note = projected_remark(audited) if audited else pending_remark if pending_remark and not case_ids else "；".join(note_parts)
    row = f"|{dt}|{name}（{code}）|{code}|{side_cn}|{qty:,}|{price:.3f}|{gross:,.2f}|{fee_text}|{cash_text}|{note}| <!-- {marker} -->"

    table_start = text.index("|日期时间|标的|代码|动作|数量|成交价|成交本金|实际费用|资金发生额|归属/备注|")
    table_end = text.index(section_end, table_start)
    table = text[table_start:table_end]
    lines = table.splitlines()
    marker_index = next((index for index, line in enumerate(lines) if marker in line), None)
    identity = f"|{dt}|{name}（{code}）|{code}|{side_cn}|{qty:,}|{price:.3f}|{gross:,.2f}|"
    economic_index = next((index for index, line in enumerate(lines) if line.startswith(identity)), None)
    enrichment_only = str(event.get("replay_semantics") or "").upper() == "FACT_ENRICHMENT_ONLY"
    if enrichment_only and economic_index is not None:
        lines[economic_index] = row
        if marker_index is not None and marker_index != economic_index:
            del lines[marker_index]
        updated_table = "\n".join(lines).rstrip("\n") + "\n" * (len(table) - len(table.rstrip("\n")))
        text = text[:table_start] + updated_table + text[table_end:]
    elif marker_index is not None:
        lines[marker_index] = row
        updated_table = "\n".join(lines).rstrip("\n") + "\n" * (len(table) - len(table.rstrip("\n")))
        text = text[:table_start] + updated_table + text[table_end:]
    elif economic_index is not None:
        lines[economic_index] = row
        updated_table = "\n".join(lines).rstrip("\n") + "\n" * (len(table) - len(table.rstrip("\n")))
        text = text[:table_start] + updated_table + text[table_end:]
    else:
        idx = text.index(section_end)
        text = text[:idx].rstrip() + "\n" + row + "\n" + text[idx:]

    text = normalize_index(text)

    # Recompute the unique index counts from the actual table instead of carrying
    # a hand-maintained number that can lag a newly confirmed fill.
    table_start = text.index("|日期时间|标的|代码|动作|数量|成交价|成交本金|实际费用|资金发生额|归属/备注|")
    table_end = text.index(section_end, table_start)
    rows = []
    for line in text[table_start:table_end].splitlines():
        if is_transaction_index_row(line):
            rows.append(line)
    total = len(rows)
    etf_count = sum("ETF（" in line for line in rows)
    stock_count = total - etf_count
    dates = [line.split("|")[1][:10] for line in rows]
    last_date = max(dates) if dates else ""
    text = re.sub(
        r"统计区间为2026-07-13至\d{4}-\d{2}-\d{2}，共\d+笔证券交易：ETF \d+笔、个股\d+笔。",
        f"统计区间为2026-07-13至{last_date}，共{total}笔证券交易：ETF {etf_count}笔、个股{stock_count}笔。",
        text,
        count=1,
    )
    text = re.sub(r"不属于\d+笔证券交易", f"不属于{total}笔证券交易", text, count=1)
    table_start = text.index("|日期时间|标的|代码|动作|数量|成交价|成交本金|实际费用|资金发生额|归属/备注|")
    table_end = text.index(section_end, table_start)
    text = _refresh_current_fee_projection(text, table_start, table_end)
    write_formal_text_if_changed(ROOT, EXPERIENCE.name, text)


def _refresh_current_fee_projection(text: str, table_start: int, table_end: int) -> str:
    """Project current cumulative ETF fees from canonical facts without rewriting PIT history."""
    try:
        from confirmed_trade_facts import canonical_etf_fee_projection
        equity_path = ROOT / "data" / "state" / "etf_strategy_equity.json"
        equity = load_json(equity_path) if equity_path.exists() else {}
        projection = canonical_etf_fee_projection(ROOT, equity.get("trades") or [])
    except (OSError, ValueError, TypeError, ImportError):
        return text
    rows = [line for line in text[table_start:table_end].splitlines() if is_transaction_index_row(line)]
    dates = [line.split("|")[1][:10] for line in rows]
    last_date = max(dates) if dates else ""
    pending = "无" if projection["pending_fee_count"] == 0 else f"{projection['pending_fee_count']}笔"
    sentence = f"截至{last_date}累计已确认ETF费用{projection['effective_confirmed_fee_sum']:.2f}元；待确认费用：{pending}。"
    return re.sub(r"截至.*?。", sentence, text, count=1)

def write_trade_review_required(event: dict) -> None:
    event_id = str(event.get("event_id") or "")
    if not event_id:
        return
    path = ROOT / "events" / "research" / "decision_outcomes" / f"TRADE_COMPLETED_REVIEW_REQUIRED_{event_id}.json"
    if path.exists():
        return
    atomic_json_write(path, {
        "event_type": "TRADE_COMPLETED_REVIEW_REQUIRED",
        "event_id": event_id,
        "notification_id": event.get("notification_id"),
        "related_decision_id": event.get("linked_decision_id"),
        "execution_date": event.get("execution_date"),
        "confirmation_date": event.get("confirmation_date"),
        "security_code": event.get("code"),
        "security_name": event.get("name"),
        "side": event.get("side"),
        "quantity": event.get("quantity"),
        "price": event.get("price"),
        "amount": event.get("amount"),
        "review_status": "PENDING_FORMAL_REVIEW",
        "objective_fields": ["trade_event", "strategy_risk_rate_change", "cash_change", "next_observation_point"],
        "safety_boundary": "只生成客观复盘待办，不自动判断交易正确/错误，不修改MASTER，不生成新的交易动作。",
    })


def _explicit_fact_type(request: dict) -> str:
    return str(
        request.get("formal_fact_type")
        or request.get("fact_type")
        or request.get("ingress_intent")
        or ""
    ).strip().upper()



def _account_fact_trade_is_executable(trade: dict) -> bool:
    """Recognize an executed security row explicitly present in a broker statement.

    Account screenshots may also carry non-ETF account transactions such as
    convertible-bond allotment/payment rows.  Those remain account facts and
    must not be promoted into the ETF execution-event stream.  No trade is
    inferred from balances, positions, or cash deltas.
    """
    if not isinstance(trade, dict):
        return False
    code = str(trade.get("code") or trade.get("security_code") or "").strip()
    side = str(trade.get("side") or trade.get("operation") or "").strip().upper()
    execution_time = (
        trade.get("executed_at")
        or trade.get("executed_at_beijing")
        or trade.get("trade_time")
        or trade.get("trade_time_beijing")
    )
    asset_marker = " ".join(
        str(trade.get(key) or "").strip().upper()
        for key in ("asset_type", "security_type", "trade_type")
    )
    non_execution_markers = ("BOND", "债", "配售", "申购", "中签", "缴款")
    if any(marker in asset_marker for marker in non_execution_markers):
        return False
    valid_side = side in {"BUY", "SELL", "B", "S", "买", "卖", "买入", "卖出"} or "买" in side or "卖" in side
    return bool(
        re.fullmatch(r"\d{6}", code)
        and valid_side
        and trade.get("quantity") is not None
        and trade.get("price") is not None
        and execution_time
    )


def _request_trade_events(request: dict) -> list[dict]:
    """Normalize all explicit broker trade ingress shapes.

    Top-level trade_event/trade_events remain the preferred canonical shape.
    When a broker screenshot request also carries transaction rows under the
    canonical account_fact.trades field, merge only rows with explicit
    execution evidence into the same event path.  Exact duplicates are
    suppressed; distinct statement rows are never discarded.  This closes the
    ingress gap without inferring trades from account balances or positions.
    """
    explicit: list[dict] = []
    plural = request.get("trade_events")
    if isinstance(plural, list) and all(isinstance(item, dict) for item in plural):
        explicit.extend(plural)
    singular = request.get("trade_event")
    if isinstance(singular, dict):
        explicit.append(singular)

    account_fact = request.get("account_fact")
    statement_trades = account_fact.get("trades") if isinstance(account_fact, dict) else None
    # Broker screenshot envelopes may carry executed rows at the request root
    # as ``trades`` while account_fact contains only positions.
    # Both are explicit broker evidence; never infer a trade from balances.
    root_trades = request.get("trades")
    if isinstance(root_trades, list) and root_trades:
        statement_trades = list(statement_trades or []) + list(root_trades)
    confirmed_trades = account_fact.get("confirmed_trades") if isinstance(account_fact, dict) else None
    if isinstance(confirmed_trades, list) and confirmed_trades:
        statement_trades = list(statement_trades or []) + list(confirmed_trades)
    if not isinstance(statement_trades, list) or not statement_trades:
        from security_display_identity import normalize_name
        return [normalize_name(ROOT, row) for row in explicit]

    screenshot_confirmed_at = (
        request.get("screenshot_captured_at_beijing")
        or request.get("account_updated_at")
        or account_fact.get("account_screenshot_captured_at_beijing")
        or account_fact.get("updated_at")
        or request.get("requested_at_beijing")
    )
    source = (account_fact.get("source") if isinstance(account_fact, dict) else None) or request.get("source") or "BROKER_SCREENSHOT"

    def same_trade(left: dict, right: dict) -> bool:
        if not _compatible_broker_ids(left, right):
            return False
        left_code = str(left.get("code") or left.get("security_code") or "").strip()
        right_code = str(right.get("code") or right.get("security_code") or "").strip()
        left_side = str(left.get("side") or left.get("action") or "").upper().strip()
        right_side = str(right.get("side") or right.get("action") or "").upper().strip()
        if not left_code or left_code != right_code or not left_side or left_side != right_side:
            return False
        if str(left.get("quantity") or "") != str(right.get("quantity") or ""):
            return False
        if str(left.get("price") or "") != str(right.get("price") or ""):
            return False
        left_time = str(left.get("executed_at") or left.get("executed_at_beijing") or "").strip()
        right_time = str(right.get("executed_at") or right.get("executed_at_beijing") or "").strip()
        return not left_time or not right_time or left_time == right_time

    normalized = list(explicit)
    for raw in statement_trades:
        if not _account_fact_trade_is_executable(raw):
            continue
        trade = dict(raw)
        if not trade.get("code") and trade.get("security_code"):
            trade["code"] = trade["security_code"]
        if not trade.get("name") and trade.get("security_name"):
            trade["name"] = trade["security_name"]
        if not trade.get("side") and trade.get("operation"):
            operation = str(trade["operation"]).strip()
            trade["side"] = "BUY" if "买" in operation else "SELL" if "卖" in operation else operation
        if not trade.get("executed_at") and trade.get("executed_at_beijing"):
            trade["executed_at"] = trade["executed_at_beijing"]
        if not trade.get("confirmed_at_beijing"):
            # Keep the two clocks distinct: executed_at is the broker's actual
            # execution time; confirmed_at_beijing is the later screenshot/account
            # confirmation time. The latter must not be replaced by execution time.
            if screenshot_confirmed_at:
                trade["confirmed_at_beijing"] = str(screenshot_confirmed_at)
            else:
                trade["confirmed_at_beijing"] = str(
                    trade.get("executed_at_beijing")
                    or trade.get("executed_at")
                    or trade.get("trade_time_beijing")
                    or trade.get("trade_time")
                    or ""
                ).strip()
        if screenshot_confirmed_at and not trade.get("account_confirmed_at_beijing"):
            trade["account_confirmed_at_beijing"] = str(screenshot_confirmed_at)
        trade.setdefault("source", source)
        matches = [i for i, existing in enumerate(normalized) if same_trade(trade, existing)]
        if len(matches) > 1:
            raise ValueError("ambiguous duplicate broker trade attribution evidence")
        if matches:
            i = matches[0]
            normalized[i] = merge_trade_reference_evidence(normalized[i], trade)
        else:
            normalized.append(trade)
    from security_display_identity import normalize_name
    return [normalize_name(ROOT, row) for row in normalized]

def _trade_event_id(request: dict, trade: dict, idempotency_key: str, ordinal: int, total: int) -> str:
    """Use stable, collision-resistant IDs when a batch omits explicit event IDs."""
    explicit = str(trade.get("event_id") or "").strip()
    if explicit:
        return explicit
    request_id = str(request.get("request_id") or datetime.now(SHANGHAI).strftime("%Y%m%d_%H%M%S"))
    if total == 1:
        return request_id
    suffix = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:16]
    return f"{request_id}_{ordinal + 1}_{suffix}"

# Formal Decision completion projection accepts current-main runtime completions.

def _validate_formal_completion_identity(request: dict) -> None:
    """Validate live Formal Decision completions without assuming one transport label.

    The direct task writer may omit request_type and may carry only final_content
    plus identity/hash metadata in presentation_binding.  The frozen final_content
    is the canonical body; an optional duplicated binding body, when present,
    must match it exactly.
    """
    request_type = str(request.get("request_type") or "").strip().upper()
    if request_type not in {"", "SCHEDULED_REVIEW_COMPLETION"}:
        return
    if str(request.get("task_id") or "").strip() != "ETF正式决策":
        return
    if str(request.get("formal_fact_type") or "").strip().upper() not in {"FORMAL_POST_CLOSE_REVIEW", "FORMAL_CURRENT_MAIN_DECISION"}:
        return
    if str(request.get("interaction_scenario") or "").strip().upper() != "FORMAL_DECISION":
        raise ValueError("Formal Decision completion requires interaction_scenario=FORMAL_DECISION")
    for key in ("task_run_id", "occurrence_id", "request_id", "requested_at_beijing"):
        if not str(request.get(key) or "").strip():
            raise ValueError(f"Formal Decision completion missing {key}")
    content = _extract_scheduled_review_final_content(request)
    if not content:
        raise ValueError("Formal Decision completion requires frozen final_content")
    requested = parse_time(request.get("requested_at_beijing"))
    if requested is None:
        raise ValueError("Formal Decision completion requested_at_beijing is invalid")
    first_line = content.splitlines()[0].strip() if content.splitlines() else ""
    match = re.fullmatch(r"【ETF正式决策】(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) (正式判断|降级判断|超时判断)", first_line)
    if not match:
        raise ValueError("Formal Decision FINAL_CONTENT title is invalid")
    title_time = parse_time(match.group(1) + ":00+08:00")
    requested_minute = requested.astimezone(SHANGHAI).replace(second=0, microsecond=0)
    if title_time != requested_minute:
        raise ValueError("Formal Decision FINAL_CONTENT title time does not match this run")

    binding_value = request.get("presentation_binding")
    if not isinstance(binding_value, dict):
        raise ValueError("Formal Decision completion requires presentation_binding")
    binding = dict(binding_value)
    binding_content = str(binding.get("full_content") or "")
    if binding_content and binding_content != content:
        raise ValueError("Formal Decision completion frozen content mismatch")

    supplied_hashes = [
        str(request.get("content_hash") or "").strip(),
        str(binding.get("content_hash") or "").strip(),
    ]
    expected_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    if any(not re.fullmatch(r"[0-9a-fA-F]{64}", value) for value in supplied_hashes):
        raise ValueError("Formal Decision completion content_hash is missing or malformed")
    if any(value.lower() != expected_hash for value in supplied_hashes):
        raise ValueError("Formal Decision completion content_hash does not match final_content")
    request["presentation_binding"] = binding


def is_formal_decision_completion(request: dict) -> bool:
    """Recognize the shared Formal Decision completion contract independent of actor label.

    Live completions normally carry request_type=SCHEDULED_REVIEW_COMPLETION.
    Older valid completions may omit that transport label while retaining the
    full task/report/fact/presentation binding; those must remain replayable
    without mutating the immutable completion object.
    """
    binding = request.get("presentation_binding") if isinstance(request.get("presentation_binding"), dict) else {}
    request_type = str(request.get("request_type") or "").strip().upper()
    return (
        request_type in {"", "SCHEDULED_REVIEW_COMPLETION"}
        and str(request.get("formal_fact_type") or "").strip().upper() in {"FORMAL_POST_CLOSE_REVIEW", "FORMAL_CURRENT_MAIN_DECISION"}
        and str(request.get("task_id") or "").strip() == "ETF正式决策"
        and str(request.get("report_type") or request.get("report_kind") or binding.get("report_type") or "").strip().upper() == "ETF_FORMAL_DECISION"
        and str(request.get("interaction_scenario") or "").strip().upper() == "FORMAL_DECISION"
    )


def canonical_ingress_contract_for_request(request: dict) -> dict:
    """Return the actor-side terminal canonical ingress contract for formal facts."""

    fact_type = _explicit_fact_type(request)
    scenario = str(request.get("interaction_scenario") or "").strip().upper()
    channel = str(request.get("channel") or request.get("delivery_channel") or "").strip().upper()
    report_type = str(request.get("report_type") or request.get("report_kind") or "").strip().upper()

    is_broker_fact = is_broker_screenshot_request(request)
    trade_events = request.get("trade_events")
    has_trade_events = isinstance(trade_events, list) and bool(trade_events) and all(isinstance(item, dict) for item in trade_events)
    invalid_trade_events = "trade_events" in request and (
        not has_trade_events or isinstance(request.get("trade_event"), dict)
    )
    is_trade_fact = fact_type in {"CONFIRMED_TRADE", "TRADE_EVENT"} or isinstance(request.get("trade_event"), dict) or has_trade_events
    is_decision_fact = fact_type == "FORMAL_DECISION" or isinstance(request.get("formal_decision"), dict)
    # POST_CLOSE_REVIEW is a session/scenario label as well as a review fact
    # label. An explicit formal_decision payload remains a Decision Fact and
    # must not be diverted into the review-ingress contract merely because the
    # user requested the decision after A-share close.
    is_formal_completion = is_formal_decision_completion(request)
    is_review_fact = (
        (
            fact_type in {"FORMAL_POST_CLOSE_REVIEW", "FORMAL_SCHEDULED_TRADE_REVIEW", "POST_CLOSE_REVIEW"}
            and not is_formal_completion
        )
        or (scenario == "POST_CLOSE_REVIEW" and not is_decision_fact and not is_trade_fact and not is_formal_completion)
    )
    is_report_delivery = channel in {"REPORT", "REPORT_DELIVERY"} or report_type in {"ETF_TRADE_REVIEW", "SCHEDULED_TRADE_REVIEW"}

    if is_formal_completion:
        return {
            "required": False,
            "terminal_state": CANONICAL_INGRESS_NOT_APPLICABLE,
            "reason": "formal_decision_completion_projection",
        }

    if not any([is_broker_fact, is_review_fact, is_trade_fact, is_decision_fact]):
        return {
            "required": False,
            "terminal_state": CANONICAL_INGRESS_NOT_APPLICABLE,
            "reason": "not_a_formal_fact_ingress_request",
        }

    receipt = request.get("_ingress_path") or request.get("canonical_request_path") or request.get("request_path")
    submission_result = request.get("canonical_ingress_result") or request.get("canonical_submission_result")
    if isinstance(submission_result, dict):
        result_status = str(submission_result.get("status") or submission_result.get("terminal_state") or "").strip().upper()
        result_receipt = submission_result.get("receipt") or submission_result.get("receipt_path") or submission_result.get("commit_sha")
        if result_receipt and result_status in {"SUBMITTED", "SUCCESS", CANONICAL_INGRESS_SUBMITTED}:
            receipt = result_receipt
    if not receipt:
        return {
            "required": True,
            "terminal_state": CANONICAL_INGRESS_FAILED_EXPLICITLY,
            "reason": "missing_durable_ingress_receipt",
        }

    if invalid_trade_events:
        return {
            "required": True,
            "terminal_state": CANONICAL_INGRESS_FAILED_EXPLICITLY,
            "reason": "invalid_trade_events",
        }

    if is_broker_fact:
        if isinstance(request.get("account_fact"), dict) or isinstance(request.get("trade_event"), dict) or has_trade_events:
            return {
                "required": True,
                "terminal_state": CANONICAL_INGRESS_SUBMITTED,
                "reason": "broker_account_fact_request_submitted",
            }
        return {
            "required": True,
            "terminal_state": CANONICAL_INGRESS_FAILED_EXPLICITLY,
            "reason": "missing_account_fact",
        }

    if is_review_fact:
        if isinstance(request.get("formal_review"), dict) or isinstance(request.get("review"), dict):
            return {
                "required": True,
                "terminal_state": CANONICAL_INGRESS_SUBMITTED,
                "reason": "post_close_review_request_submitted",
            }
        if is_report_delivery:
            return {
                "required": True,
                "terminal_state": CANONICAL_INGRESS_FAILED_EXPLICITLY,
                "reason": "report_delivery_is_not_canonical_review_ingress",
            }
        return {
            "required": True,
            "terminal_state": CANONICAL_INGRESS_FAILED_EXPLICITLY,
            "reason": "missing_formal_review",
        }

    if is_trade_fact:
        if isinstance(request.get("trade_event"), dict) or has_trade_events:
            return {
                "required": True,
                "terminal_state": CANONICAL_INGRESS_SUBMITTED,
                "reason": "confirmed_trade_request_submitted",
            }
        return {
            "required": True,
            "terminal_state": CANONICAL_INGRESS_FAILED_EXPLICITLY,
            "reason": "missing_trade_event",
        }

    if is_decision_fact:
        if isinstance(request.get("formal_decision"), dict):
            return {
                "required": True,
                "terminal_state": CANONICAL_INGRESS_SUBMITTED,
                "reason": "formal_decision_request_submitted",
            }
        return {
            "required": True,
            "terminal_state": CANONICAL_INGRESS_FAILED_EXPLICITLY,
            "reason": "missing_formal_decision",
        }

    return {
        "required": False,
        "terminal_state": CANONICAL_INGRESS_NOT_APPLICABLE,
        "reason": "not_a_formal_fact_ingress_request",
    }


def is_broker_screenshot_request(request: dict) -> bool:
    """Recognize broker facts from an explicit contract, with legacy compatibility.

    Free-form provenance remains metadata; it is not the business contract.
    The historical query-time request is accepted because its stable reason and
    ChatGPT origin explicitly identify a broker screenshot adoption.
    """
    explicit = _explicit_fact_type(request)
    if explicit in {"BROKER_ACCOUNT_SNAPSHOT", "ACCOUNT_FACT_CONFIRMATION", "BROKER_SCREENSHOT"}:
        return True
    if str(request.get("interaction_scenario") or "").strip().upper() == "BROKER_SCREENSHOT_SYNC":
        return True
    if str(request.get("source") or "").strip().upper() == "CHATGPT_USER_BROKER_SCREENSHOT":
        return True
    reason = str(request.get("reason") or "").strip().upper()
    requested_by = str(request.get("requested_by") or "").strip().lower()
    return (
        requested_by == "chatgpt"
        and reason == "USER_BROKER_SCREENSHOT_QUERY_TIME_REFRESH"
    )


def refresh_confirmed_snapshot_metadata(account: dict, supplied: dict, request: dict) -> dict:
    """Refresh snapshot-scoped aliases from evidence, never account economics."""
    if not isinstance(supplied.get("positions"), list) or not _has_broker_snapshot_summary(supplied):
        return account
    result = json.loads(json.dumps(account))
    market_date = str(request.get("market_date") or supplied.get("last_confirmed_market_date") or "")[:10]
    if not market_date:
        return result
    positions = supplied["positions"]
    confirmed = [t for t in supplied.get("confirmed_trades", []) if _account_fact_trade_is_executable(t)]
    # Absence of a trade row is not proof of a complete no-trade statement.
    today_confirmed = [t for t in confirmed
                       if str(t.get("executed_at_beijing") or t.get("executed_at")
                              or t.get("trade_time_beijing") or t.get("trade_time") or "")[:10] == market_date]
    result["no_new_trade_observed"] = False if today_confirmed else None
    result["no_new_trade_confirmed"] = False if today_confirmed else None
    dates = [str(t.get("executed_at_beijing") or t.get("executed_at") or
                 t.get("trade_time_beijing") or t.get("trade_time") or "")[:10] for t in confirmed]
    dates = [d for d in dates if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", d)]
    if dates:
        result["trade_fact_as_of"] = max([str(result.get("trade_fact_as_of") or "")[:10], *dates])
    statement = supplied.get("etf_trade_statement")
    if isinstance(statement, dict) and statement.get("market_date") == market_date:
        result["etf_trade_statement"] = dict(statement)
    else:
        etf_codes = {str(p.get("code") or "") for p in positions
                     if isinstance(p, dict) and str(p.get("asset_type") or "").upper() in {"ETF", "ETF_FUND"}}
        etf_trades = [t for t in confirmed if str(t.get("code") or "") in etf_codes
                      and str(t.get("executed_at_beijing") or t.get("executed_at") or "")[:10] == market_date]
        result["etf_trade_statement"] = {
            "status": "CONFIRMED_TRADES_PRESENT_SCOPE_UNCONFIRMED" if etf_trades else "SCOPE_UNCONFIRMED",
            "market_date": market_date,
            "confirmed_buy_count": sum(str(t.get("side") or "").upper() in {"BUY", "B", "买", "买入"} for t in etf_trades),
            "confirmed_sell_count": sum(str(t.get("side") or "").upper() in {"SELL", "S", "卖", "卖出"} for t in etf_trades),
            "source": request.get("source") or supplied.get("source"),
        }
    etfs = [p for p in positions if isinstance(p, dict) and str(p.get("asset_type") or "").upper() in {"ETF", "ETF_FUND"}]
    if etfs and all(safe_float(p.get("market_value")) is not None for p in etfs):
        result["etf_market_value"] = round(sum(safe_float(p["market_value"]) for p in etfs), 2)
    if supplied.get("stock_market_value") is not None:
        result["market_value"] = supplied["stock_market_value"]
    if supplied.get("screenshot_account_position_pct") is not None:
        result["position_pct"] = supplied["screenshot_account_position_pct"]
        result["position_ratio_pct"] = supplied["screenshot_account_position_pct"]
    # Legacy risk exposure is not the same as the broker's account position ratio.
    result["exposure_pct"] = supplied.get("exposure_pct")
    for key in ("source_snapshot_time_beijing", "broker_displayed_at_beijing",
                "account_screenshot_captured_at_beijing", "screenshot_display_time"):
        result[key] = supplied.get(key) or None
    result.pop("carry_forward_reason", None)
    result["note"] = f"{market_date}账户事实以本次券商快照为准；成交仅按已确认记录，不推断未展示成交。"
    result["position_projection_note"] = "持仓来自本次完整券商快照；未确认字段不从旧快照继承。"
    return result


def normalize_broker_account_fact_ingress(request: dict, supplied: object) -> tuple[object, int]:
    """Move explicitly typed non-security screenshot rows out of positions.

    No security identity is inferred. Rows are moved only when the ingress
    explicitly declares a non-security account asset type and supplies a name.
    Unknown security-like rows remain fail-closed.
    """
    if not is_broker_screenshot_request(request) or not isinstance(supplied, dict):
        return supplied, 0
    positions = supplied.get("positions")
    request_type = str(request.get("request_type") or "").strip().upper()
    # TRADE_FACT_REFRESH intentionally carries only confirmed_trades and
    # derives positions from the prior canonical account fact. It still needs
    # the broker-ingress timestamp normalization below.
    normalized = json.loads(json.dumps(supplied))
    # A trade-only ingress is an event delta, never a complete account
    # snapshot.  The request adapter may carry legacy account aliases, but an
    # absent/empty positions list must not clear the prior canonical holdings.
    if request_type == "TRADE_FACT_REFRESH":
        normalized["_trade_only_ingress"] = True
    # Explicit screenshot-scoped fields are authoritative for this ingress.
    # Do not let stale uncertainty or timestamps survive a newer confirmed
    # screenshot when the request supplies the replacement value.
    for field in (
        "unconfirmed_visible_items",
        "broker_displayed_at_beijing",
        "account_screenshot_captured_at_beijing",
        "account_fact_derivation_note",
    ):
        if field in supplied:
            normalized[field] = supplied[field]
    # Normalize display-oriented screenshot aliases at the account ingress.
    # Formal Decision later consumes only the latest canonical account_fact.
    aliases = {
        "total_assets": "total_asset",
        "available_cash": "cash",
        "securities_market_value": "stock_market_value",
        "floating_pnl": "holding_pnl",
    }
    for source, target in aliases.items():
        if target not in supplied and normalized.get(source) is not None:
            normalized[target] = normalized[source]
    # A broker screenshot is a new authoritative observation for the
    # screenshot-scoped account fields. Refresh the observation timestamp and
    # derived aliases from this request instead of carrying stale metadata from
    # the prior account snapshot. Historical trade, lifecycle, and settlement
    # records remain preserved by merge_account_fact.
    # Trade-only ingress carries its authoritative observation time inside
    # account_fact.updated_at.  Do not fall back to the request receipt time
    # when that field is present: the latter can be equal to or earlier than
    # the canonical account snapshot and makes a valid trade batch look stale.
    supplied_updated_at = supplied.get("updated_at") if isinstance(supplied, dict) else None
    receipt_time = (
        supplied_updated_at
        or request.get("account_updated_at")
        or request.get("submitted_at_beijing")
    )
    if receipt_time:
        normalized["updated_at"] = str(receipt_time)
    market_date = str(request.get("market_date") or "").strip()
    market_boundary = str(request.get("market_fact_boundary_beijing") or "").strip()
    observed_time = supplied.get("source_snapshot_time_beijing") or supplied.get("broker_displayed_at_beijing") or supplied.get("account_screenshot_captured_at_beijing") or supplied.get("account_snapshot_observed_at")
    if not market_boundary and observed_time:
        market_boundary = str(observed_time)
    if not market_date and market_boundary:
        market_date = str(market_boundary)[:10]
    if market_date:
        normalized["market_date"] = market_date
        normalized["last_confirmed_market_date"] = market_date
    if observed_time:
        normalized["broker_displayed_at_beijing"] = str(observed_time)
        normalized["screenshot_display_time"] = str(observed_time)
    if supplied.get("account_screenshot_captured_at_beijing"):
        normalized["account_screenshot_captured_at_beijing"] = str(supplied["account_screenshot_captured_at_beijing"])
    normalized["account_fact_derivation_note"] = (
        "当前账户金额、现金和持仓来自本次用户提供的券商截图；"
        "未显示代码的可见资产保持未确认，不并入正式ETF持仓。"
    )
    # Screenshot-scoped summary fields absent from the new screenshot must
    # become explicitly unknown instead of silently inheriting stale values.
    summary_fields = (
        "total_asset", "stock_market_value", "cash",
        "holding_pnl", "daily_pnl", "daily_pnl_pct",
    )
    # Trade-only screenshots are event deltas, not account-summary snapshots.
    # Preserve the last confirmed account totals so a trade refresh cannot
    # turn valid asset data into an artificial unknown value.
    normalized["_screenshot_clear_missing_fields"] = [] if not _is_complete_account_snapshot(normalized) else [
        field for field in summary_fields
        if field not in supplied and not (
            field == "total_asset" and "total_assets" in supplied
            or field == "stock_market_value" and "securities_market_value" in supplied
            or field == "cash" and "available_cash" in supplied
            or field == "holding_pnl" and "floating_pnl" in supplied
        )
    ]
    normalized.setdefault("source", request.get("source") or "CHATGPT_USER_BROKER_SCREENSHOT")
    if _has_broker_snapshot_summary(normalized):
        # A trade-refresh envelope can carry a full broker snapshot as well
        # as fills. Bind the observed account summary to that request rather
        # than inheriting the ID from the preceding account.
        identity_input = {key: value for key, value in normalized.items()
                          if not key.startswith("account_snapshot_")}
        explicit_snapshot_id = "" if normalized.get("_trade_only_ingress") else str(normalized.get("account_snapshot_id") or "").strip()
        snapshot_id = explicit_snapshot_id or _account_snapshot_identity(request, identity_input)
        for reported, canonical in (
            ("reported_total_asset", "total_asset"),
            ("reported_stock_market_value", "stock_market_value"),
            ("broker_reported_available_cash", "cash"),
        ):
            if normalized.get(reported) is None:
                normalized[reported] = normalized[canonical]
        normalized["account_snapshot_id"] = snapshot_id
        normalized["account_snapshot_version"] = snapshot_id
        normalized["account_snapshot_source_request_id"] = str(request.get("request_id") or "")
        normalized["account_snapshot_observed_at"] = str(observed_time or normalized.get("updated_at") or "")
        receipt = request.get("submitted_at_beijing") or request.get("requested_at_beijing")
        if receipt:
            normalized["account_snapshot_received_at"] = str(receipt)
        else:
            normalized["account_snapshot_received_at"] = datetime.now(SHANGHAI).isoformat(timespec="seconds")
    # Keep display aliases synchronized with the current screenshot facts.
    if normalized.get("total_asset") is not None:
        normalized["total_assets"] = normalized["total_asset"]
    if normalized.get("cash") is not None:
        normalized["available_cash"] = normalized["cash"]
        normalized["deployable_cash_before_settlement"] = normalized["cash"]
    if normalized.get("stock_market_value") is not None:
        normalized["securities_market_value"] = normalized["stock_market_value"]
        normalized["total_market_value"] = normalized["stock_market_value"]
    # Keep legacy account readers aligned with the current screenshot aliases.
    if normalized.get("daily_pnl") is not None:
        normalized["day_pnl"] = normalized["daily_pnl"]
    if normalized.get("daily_pnl_pct") is not None:
        normalized["day_pnl_pct"] = normalized["daily_pnl_pct"]
    kept = []
    unresolved = list(normalized.get("unresolved_assets") or [])
    moved = 0
    non_security_types = {"BOND", "CONVERTIBLE_BOND", "DEBT", "ACCOUNT_ASSET"}
    for index, position in enumerate(normalized.get("positions") or []):
        if not isinstance(position, dict):
            kept.append(position)
            continue
        code = str(position.get("code") or "").strip()
        asset_type = str(position.get("asset_type") or "").strip().upper()
        name = str(position.get("name") or position.get("security_name") or "").strip()
        # Explicitly typed, code-confirmed convertible bonds are securities.
        # Preserve their security subtype while using the canonical asset class.
        if re.fullmatch(r"\d{6}", code) and asset_type == "CONVERTIBLE_BOND":
            position = dict(position)
            position["asset_type"] = "OTHER"
            position["security_type"] = "CONVERTIBLE_BOND"
        if not re.fullmatch(r"\d{6}", code) and asset_type in non_security_types and name:
            row = dict(position)
            row["source_position_index"] = index
            row["identity_status"] = "UNRESOLVED_NON_SECURITY_ASSET"
            row["resolution_boundary"] = "No security code inferred from screenshot"
            unresolved.append(row)
            moved += 1
        else:
            kept.append(position)
    # Persist per-row normalization even when no unresolved asset was moved.
    normalized["positions"] = kept
    if moved:
        normalized["unresolved_assets"] = unresolved
    # Broker labels are retained as evidence, not promoted to canonical names.
    from security_display_identity import normalize_name
    for field in ("positions", "confirmed_trades", "trades"):
        if isinstance(normalized.get(field), list):
            normalized[field] = [normalize_name(ROOT, row) if isinstance(row, dict) else row
                                 for row in normalized[field]]
    normalized = refresh_confirmed_snapshot_metadata(normalized, supplied, request)
    return normalized, moved


def validate_broker_account_fact_ingress(request: dict, supplied: object) -> str:
    """Fail fast on malformed ChatGPT-translated broker account facts.

    This validates transport shape only. It does not infer security identity,
    trading permission, or market facts from names.
    """
    if not is_broker_screenshot_request(request):
        return ""
    if supplied is None:
        # A broker screenshot request must carry the canonical account_fact
        # envelope. Silently accepting account_after_screenshot (or any other
        # non-canonical field) leaves the request durable but unconsumed and
        # makes the downstream gate appear stuck.
        if "account_after_screenshot" in request or "positions" in request:
            return "broker screenshot request must provide account_fact"
        return ""
    if not isinstance(supplied, dict):
        return "broker account_fact must be an object"
    positions = supplied.get("positions")
    if positions is None:
        return ""
    if not isinstance(positions, list):
        return "broker account_fact.positions must be a list"
    seen: set[str] = set()
    for index, position in enumerate(positions):
        if not isinstance(position, dict):
            return f"broker account_fact.positions[{index}] must be an object"
        code = str(position.get("code") or "").strip()
        if not re.fullmatch(r"\d{6}", code):
            return f"broker account_fact.positions[{index}].code must be a six-digit security code"
        if code in seen:
            return f"broker account_fact.positions contains duplicate code {code}"
        seen.add(code)
        if position.get("quantity") is None:
            return f"broker account_fact.positions[{index}].quantity is required"
        try:
            float(position.get("quantity"))
        except (TypeError, ValueError):
            return f"broker account_fact.positions[{index}].quantity must be numeric"
        asset_type = str(position.get("asset_type") or "").strip().upper()
        if asset_type and asset_type not in {"ETF", "STOCK", "FUND", "OTHER"}:
            return f"broker account_fact.positions[{index}].asset_type is invalid"
    return ""


def _has_final_broker_positions(supplied: dict) -> bool:
    positions = supplied.get("positions")
    mode = str(supplied.get("positions_completeness") or "").strip().upper()
    # Legacy full account screenshots have all three headline fields.
    # Positions alone, without an explicit completeness declaration, are
    # only a partial observation, even if several rows are visible.
    summary = all(any(_snapshot_number(supplied.get(k)) is not None for k in keys)
                  for keys in (("total_asset", "total_assets"), ("cash", "available_cash"),
                               ("stock_market_value", "securities_market_value")))
    return isinstance(positions, list) and (mode == "COMPLETE" or (not mode and bool(positions) and summary))


def _has_broker_snapshot_summary(supplied: dict) -> bool:
    source = str(supplied.get("source") or "").upper()
    required = ("total_asset", "cash", "stock_market_value")
    has_core_summary = all(_snapshot_number(supplied.get(field)) is not None for field in required)
    return ("BROKER" in source or "SCREENSHOT" in source) and has_core_summary and _has_final_broker_positions(supplied)


def _is_complete_account_snapshot(supplied: dict) -> bool:
    # Keep the existing full-snapshot validator separate from transport-level
    # trade refresh, whose settlement and event handling are independent.
    return _has_final_broker_positions(supplied) and _has_broker_snapshot_summary(supplied)


def _snapshot_number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _reject_account_snapshot_cross_domain_mutation(prior: dict, supplied: dict) -> None:
    """A broker snapshot may replace account facts, never formal or lifecycle facts."""
    if not _is_complete_account_snapshot(supplied):
        return
    protected = ("formal_action", "formal_decision", "lifecycle")
    for field in protected:
        if field not in supplied:
            continue
        incoming = supplied.get(field)
        existing = prior.get(field)
        if incoming not in (None, {}, []) and incoming != existing:
            raise ValueError(
                f"account snapshot cannot modify non-account field {field}"
            )


def _validate_account_snapshot_candidate(candidate: dict, supplied: dict) -> None:
    """Fail closed before persistence when one screenshot batch is internally inconsistent."""
    if not _is_complete_account_snapshot(supplied):
        return
    positions = candidate.get("positions")
    if not isinstance(positions, list):
        raise ValueError("account snapshot positions must be a list")
    seen = set()
    position_market_value = 0.0
    for index, position in enumerate(positions):
        if not isinstance(position, dict):
            raise ValueError(f"account snapshot positions[{index}] must be an object")
        code = str(position.get("code") or "").strip()
        if not re.fullmatch(r"\d{6}", code):
            raise ValueError(f"account snapshot positions[{index}] has invalid security code")
        if code in seen:
            raise ValueError(f"account snapshot contains duplicate security code {code}")
        seen.add(code)
        asset_type = str(position.get("asset_type") or "").strip().upper()
        if asset_type and asset_type not in {"ETF", "STOCK", "FUND", "OTHER"}:
            raise ValueError(f"account snapshot positions[{index}] has invalid asset_type")
        market_value = _snapshot_number(position.get("market_value"))
        if market_value is not None:
            position_market_value += market_value

    total_asset = _snapshot_number(candidate.get("total_asset"))
    cash = _snapshot_number(candidate.get("cash"))
    stock_market_value = _snapshot_number(candidate.get("stock_market_value"))
    if total_asset is None or cash is None or stock_market_value is None:
        raise ValueError("account snapshot requires total_asset, cash and stock_market_value")
    reconciliation_delta = round(total_asset - cash - stock_market_value, 2)
    if abs(reconciliation_delta) > 1.00:
        raise ValueError(
            "account snapshot amount reconciliation failed: "
            f"total_asset={total_asset}, cash={cash}, stock_market_value={stock_market_value}"
        )
    if reconciliation_delta:
        candidate["account_reconciliation_warning"] = {
            "type": "SMALL_UNRECONCILED_AMOUNT",
            "delta": reconciliation_delta,
            "status": "PENDING_STATEMENT_RECONCILIATION",
            "note": "小额差额暂不归因于现金、费用或其他字段，待后续券商对账单复核。",
        }
    if positions and any(_snapshot_number(p.get("market_value")) is None for p in positions):
        raise ValueError("account snapshot position market_value is required for reconciliation")
    # Broker screenshots capture the headline market value and rows at slightly
    # different ticks.  Preserve both broker-displayed values, but do not reject
    # an otherwise valid snapshot for a small intraday quote drift.  Keep the
    # tolerance aligned with the existing account-total reconciliation rule.
    position_market_value_delta = round(position_market_value - stock_market_value, 2)
    if abs(position_market_value_delta) > 1.00:
        raise ValueError(
            "account snapshot position market value reconciliation failed: "
            f"positions={round(position_market_value, 2)}, stock_market_value={stock_market_value}"
        )
    if position_market_value_delta:
        candidate["position_market_value_reconciliation_warning"] = {
            "type": "INTRADAY_QUOTE_DRIFT",
            "delta": position_market_value_delta,
            "status": "PENDING_SNAPSHOT_RECONCILIATION",
            "note": "持仓逐项市值与截图顶部股票市值存在小额盘中行情漂移，保留原始展示值，不归因于费用或现金。",
        }


def _canonicalize_account_positions(prior: dict, supplied: dict, merged: dict) -> None:
    """Build one canonical row per security code after account-fact merge.

    A broker screenshot is a complete observation of the visible positions.
    When a prior trade-driven row and the screenshot row share a code, the
    screenshot row is authoritative.  Historical rows not present in the
    screenshot are retained only for non-screenshot/event-driven merges.
    """
    rows = merged.get("positions")
    if not isinstance(rows, list):
        return
    supplied_rows = supplied.get("positions")
    supplied_by_code = {}
    prior_by_code = {
        str(row.get("code") or "").strip(): row
        for row in (prior.get("positions") or [])
        if isinstance(row, dict) and str(row.get("code") or "").strip()
    }
    for index, row in enumerate(supplied_rows or []):
        if not isinstance(row, dict):
            continue
        code = str(row.get("code") or "").strip()
        if not code:
            continue
        if code in supplied_by_code:
            raise ValueError(
                "account snapshot contains duplicate security code "
                f"{code!r} at positions[{index}]"
            )
        supplied_by_code[code] = json.loads(json.dumps(row))
    # A broker screenshot is a complete position observation. Rebuild the
    # position table from this batch instead of retaining positions absent from
    # the screenshot; event-driven merges continue to preserve prior history.
    snapshot_mode = _is_complete_account_snapshot(supplied)
    complete_positions = _has_final_broker_positions(supplied) and (
        "BROKER" in str(supplied.get("source") or "").upper()
        or "SCREENSHOT" in str(supplied.get("source") or "").upper()
    ) and str(supplied.get("positions_completeness") or "").upper() != "CARRY_FORWARD_PLUS_CONFIRMED_TRADE_DELTA"
    canonical = {}
    order = []
    # A positions-only complete screenshot is authoritative for quantities;
    # partial screenshots must never erase positions outside the frame.
    source_rows = supplied_rows if complete_positions or snapshot_mode else (
        list(prior.get("positions") or []) if isinstance(supplied_rows, list) else rows
    )
    for row in source_rows or []:
        if not isinstance(row, dict):
            continue
        code = str(row.get("code") or "").strip()
        if not code:
            continue
        if code in canonical:
            raise ValueError(f"account snapshot contains duplicate security code {code}")
        order.append(code)
        canonical_row = json.loads(json.dumps(row))
        # Security code is the identity.  A broker screenshot may abbreviate
        # the display name; preserve the existing canonical name for the same
        # code so a snapshot cannot regress formal identity labels.
        prior_row = prior_by_code.get(code)
        if prior_row and prior_row.get("name"):
            canonical_row["name"] = prior_row["name"]
        canonical[code] = canonical_row
    if not snapshot_mode and not complete_positions:
        for code, row in supplied_by_code.items():
            if code in canonical:
                prior_row = canonical[code]
                if not _has_final_broker_positions(supplied):
                    # Missing columns in a partial screenshot are not new facts.
                    canonical[code] = {**prior_row, **row}
                    if row.get("quantity") != prior_row.get("quantity") and "quantity" in row:
                        for field in ("market_value", "holding_pnl", "holding_pnl_pct", "pnl"):
                            if field not in row:
                                canonical[code][field] = None
                else:
                    canonical[code] = row
            else:
                order.append(code)
                canonical[code] = row
    merged["positions"] = [canonical[code] for code in order if code in canonical]


def merge_account_fact(prior: dict, supplied: dict) -> dict:
    """Merge confirmed screenshot facts and derive settlement cash canonically."""
    merged = json.loads(json.dumps(prior or {}))
    _reject_account_snapshot_cross_domain_mutation(prior or {}, supplied or {})
    clear_missing = list(supplied.get("_screenshot_clear_missing_fields") or [])
    # Keep the safety invariant at the merge boundary as well. Historical
    # request adapters may omit the internal marker, but an explicit broker
    # screenshot source still makes absent summary fields unknown.
    source = str(supplied.get("source") or "").upper()
    if not clear_missing and _is_complete_account_snapshot(supplied) and ("BROKER" in source or "SCREENSHOT" in source):
        aliases = {
            "total_asset": "total_assets",
            "stock_market_value": "securities_market_value",
            "cash": "available_cash",
            "holding_pnl": "floating_pnl",
        }
        clear_missing = [
            field for field in (
                "total_asset", "stock_market_value", "cash",
                "holding_pnl", "daily_pnl", "daily_pnl_pct",
            )
            if field not in supplied and aliases.get(field) not in supplied
        ]
    for field in clear_missing:
        merged[field] = None
    for key, value in (supplied or {}).items():
        if key not in {"positions", "settlement_obligations", "_screenshot_clear_missing_fields", "_trade_only_ingress"} and value is not None:
            merged[key] = json.loads(json.dumps(value))

    if _has_broker_snapshot_summary(supplied):
        # Full broker observations supersede all screenshot-scoped aliases,
        # even in TRADE_FACT_REFRESH transport. Unknown is not zero or old.
        for canonical, alias in (
            ("holding_pnl", "floating_pnl"), ("daily_pnl", "day_pnl"),
            ("daily_pnl_pct", "day_pnl_pct"),
        ):
            value = supplied.get(canonical) if canonical in supplied else supplied.get(alias)
            merged[canonical] = value
            merged[alias] = value
        observed = (supplied.get("source_snapshot_time_beijing") or supplied.get("broker_displayed_at_beijing")
                    or supplied.get("account_snapshot_observed_at"))
        merged["screenshot_display_time"] = observed
        if observed:
            merged["last_confirmed_market_date"] = str(observed)[:10]
        merged["cash_fact_status"] = "BROKER_CONFIRMED"
        merged["cash_fact_source"] = supplied.get("source")
        merged["cash_precision"] = "BROKER_REPORTED"
        merged.pop("cash_derived_before_unconfirmed_fees", None)
        # These fields describe the superseded estimates, not confirmed fees.
        merged.pop("trade_derived_state", None)

    if _is_complete_account_snapshot(supplied or {}):
        merged.setdefault("account_snapshot_id", supplied.get("account_snapshot_id"))
        merged.setdefault("account_snapshot_version", supplied.get("account_snapshot_version"))
        merged.setdefault("account_snapshot_source_request_id", supplied.get("account_snapshot_source_request_id"))
        merged.setdefault("account_snapshot_observed_at", supplied.get("account_snapshot_observed_at"))
        merged.setdefault("account_snapshot_received_at", supplied.get("account_snapshot_received_at"))

    # Account facts have one date authority only.  The broker-confirmed
    # account date is stored as last_confirmed_market_date; legacy
    # account-level market_date is deliberately removed so it cannot drift
    # from the confirmed account fact and mislead downstream consumers.
    confirmed_market_date = (
        (str(observed)[:10] if _has_broker_snapshot_summary(supplied) and observed else None)
        or supplied.get("last_confirmed_market_date")
        or supplied.get("account_fact_market_date")
        or supplied.get("market_date")
        or merged.get("last_confirmed_market_date")
    )
    if confirmed_market_date:
        merged["last_confirmed_market_date"] = str(confirmed_market_date)
    merged.pop("market_date", None)

    # An ordinary screenshot is a partial observation.  Empty history-shaped
    # defaults from an ingress adapter must not erase canonical trade,
    # decision, fee, lifecycle, or reconciliation facts.
    for key in ("formal_action", "orders", "trades", "fee_facts", "account_reconciliation",
                "account_change_events_after_confirmed_at", "lifecycle", "confirmed_trades",
                "formal_decision", "reconciliation_metadata"):
        if key in (prior or {}) and (key not in (supplied or {}) or supplied.get(key) in (None, [], {})):
            merged[key] = json.loads(json.dumps(prior[key]))
    if _has_broker_snapshot_summary(supplied):
        merged.pop("account_summary_status", None)
        merged.pop("account_summary_as_of_beijing", None)
        merged.pop("account_positions_status", None)
    elif isinstance(supplied.get("positions"), list) and str(supplied.get("positions_completeness") or "").upper() != "CARRY_FORWARD_PLUS_CONFIRMED_TRADE_DELTA":
        merged["account_summary_status"] = "LAST_BROKER_SNAPSHOT_AFTER_PARTIAL"
        merged["account_summary_as_of_beijing"] = prior.get("account_snapshot_observed_at") or prior.get("updated_at")
        merged["account_positions_status"] = "COMPLETE_POSITIONS_ONLY" if _has_final_broker_positions(supplied) else "PARTIAL_OBSERVATION"
    elif any(supplied.get(k) is not None for k in ("total_asset", "cash", "stock_market_value")):
        merged["account_summary_status"] = "PARTIAL_BROKER_SUMMARY"
        merged["account_summary_as_of_beijing"] = supplied.get("account_snapshot_observed_at") or supplied.get("updated_at")
    # Confirmation history is cumulative, not the current screenshot's row list.
    if isinstance(supplied.get("confirmed_trades"), list):
        history = list(prior.get("confirmed_trades") or [])
        for row in supplied["confirmed_trades"]:
            if not isinstance(row, dict):
                continue
            eid = str(row.get("event_id") or "").strip()
            identity = _broker_fill_identity(row)
            if not any(isinstance(old, dict) and _compatible_broker_ids(row, old) and
                       ((eid and eid == str(old.get("event_id") or "").strip()) or
                        (identity is not None and identity == _broker_fill_identity(old))) for old in history):
                history.append(json.loads(json.dumps(row)))
        merged["confirmed_trades"] = history
    merged["settlement_obligations"] = _merge_settlement_obligations(prior or {}, supplied or {})
    for key in ("formal_action", "orders", "trades", "fee_facts", "account_reconciliation",
                "account_change_events_after_confirmed_at", "lifecycle", "confirmed_trades",
                "formal_decision", "reconciliation_metadata"):
        if key not in merged and key in (prior or {}):
            merged[key] = json.loads(json.dumps(prior[key]))
    _canonicalize_settlement_account(merged)
    _reconcile_known_ipo_events(merged)
    if isinstance(supplied.get("positions"), list):
        merged["positions"] = json.loads(json.dumps(supplied["positions"]))
    _canonicalize_account_positions(prior or {}, supplied or {}, merged)
    # Canonical position rebuilding must happen before confirmed-origin
    # annotation; otherwise the rebuild silently drops the origin fact.
    _annotate_confirmed_ipo_origins(merged)
    _validate_account_snapshot_candidate(merged, supplied or {})
    codes = [str(row.get("code") or "").strip() for row in merged.get("positions") or []]
    if len(codes) != len(set(codes)):
        raise ValueError("canonical account_fact.positions contains duplicate security code")
    return merged




def apply_superseded_trade_corrections(request: dict) -> None:
    """Retire explicitly misidentified trade events without deleting history."""
    event_ids = request.get("supersedes_trade_event_ids") or []
    if not isinstance(event_ids, list):
        return
    replacement = str(request.get("replacement_trade_event_id") or "").strip()
    for raw_id in event_ids:
        event_id = str(raw_id or "").strip()
        if not event_id or "/" in event_id or "\\" in event_id or ".." in event_id:
            continue
        path = ROOT / "events" / "trades" / f"{event_id}.json"
        if not path.exists():
            continue
        event = load_json(path)
        if str(event.get("execution_status") or "").upper() == "SUPERSEDED":
            continue
        event["execution_status"] = "SUPERSEDED"
        event["superseded_by_event_id"] = replacement or None
        event["supersession_reason"] = str(request.get("supersession_reason") or "EXPLICIT_USER_FACT_CORRECTION")
        event["linked_decision_id"] = None
        event["execution_attribution"] = {"status": "SUPERSEDED", "replacement_event_id": replacement or None}
        atomic_json_write(path, event)


def process_historical_backfill_request(request: dict) -> dict:
    """Persist confirmed historical trade facts without touching current account state."""
    if str(request.get("ingress_mode") or "").upper() != "HISTORICAL_BACKFILL":
        raise ValueError("historical backfill mode is required")
    trades = request.get("historical_trades")
    if not isinstance(trades, list) or not trades:
        raise ValueError("historical_trades must be a non-empty list")
    from trade_representation_overlap import filter_and_guard
    trades=filter_and_guard(ROOT,trades)
    if not trades:return {"trade_events_created":0,"trade_events_enriched":0}
    trade_dir = ROOT / "events" / "trades"
    trade_dir.mkdir(parents=True, exist_ok=True)
    created = enriched = 0
    for raw in trades:
        if not isinstance(raw, dict):
            raise ValueError("historical trade must be an object")
        code, side = str(raw.get("code") or "").strip(), str(raw.get("side") or "").upper()
        quantity, price = safe_float(raw.get("quantity")), safe_float(raw.get("price"))
        executed_at = str(raw.get("executed_at") or raw.get("executed_at_beijing") or "").strip()
        confirmed_at = str(raw.get("confirmed_at_beijing") or "").strip()
        adoption_at = str(raw.get("historical_fact_adopted_at") or request.get("historical_fact_adopted_at") or datetime.now(SHANGHAI).isoformat(timespec="seconds")).strip()
        market_date = str(raw.get("market_date") or executed_at[:10]).strip()
        if not code or side not in {"BUY", "SELL"} or quantity is None or price is None or not executed_at or not adoption_at or not market_date:
            raise ValueError("historical trade core fields are incomplete")
        event_id = str(raw.get("event_id") or f"HISTORICAL_{market_date}_{code}_{side}_{format(quantity, '.12g')}_{format(price, '.12g')}")
        key = str(raw.get("idempotency_key") or f"HISTORICAL_BACKFILL|{code}|{side}|{format(quantity, '.12g')}|{format(price, '.12g')}|{executed_at}")
        path = trade_dir / f"{event_id}.json"
        existing = load_json(path) if path.exists() else None
        if existing:
            for field, expected in {"code": code, "side": side, "quantity": quantity, "price": price}.items():
                actual = existing.get(field)
                numeric_field = field in {"quantity", "price"}
                normalized_actual = safe_float(actual) if numeric_field else actual
                normalized_expected = expected
                mismatch = (
                    normalized_actual is None or normalized_actual != normalized_expected
                    if numeric_field
                    else str(actual) != str(expected)
                )
                if mismatch:
                    source_path = str(request.get("_ingress_path") or "events/trades/" + f"{event_id}.json")
                    detail = (
                        f"historical core mismatch: {event_id}:{field}; "
                        f"existing_value={actual!r}; existing_type={type(actual).__name__}; "
                        f"expected_value={expected!r}; expected_type={type(expected).__name__}; "
                        f"existing_source_path={source_path}; request_id={request.get('request_id')!r}; "
                        f"normalized_existing={normalized_actual!r}; normalized_existing_type={type(normalized_actual).__name__}; "
                        f"normalized_expected={normalized_expected!r}; normalized_expected_type={type(normalized_expected).__name__}"
                    )
                    raise ValueError(detail)
            existing_executed_at = existing.get("executed_at") or existing.get("executed_at_beijing")
            if existing_executed_at and str(existing_executed_at) != executed_at:
                source_path = str(request.get("_ingress_path") or "events/trades/" + f"{event_id}.json")
                raise ValueError(
                    f"historical core mismatch: {event_id}:executed_at; "
                    f"existing_value={existing_executed_at!r}; existing_type={type(existing_executed_at).__name__}; "
                    f"expected_value={executed_at!r}; expected_type={type(executed_at).__name__}; "
                    f"existing_source_path={source_path}; request_id={request.get('request_id')!r}; "
                    f"normalized_existing={str(existing_executed_at)!r}; normalized_existing_type=str; "
                    f"normalized_expected={executed_at!r}; normalized_expected_type=str"
                )
            changed = False
            if not existing.get("historical_backfill") and confirmed_at:
                existing["confirmed_at_beijing"] = confirmed_at
                existing["confirmation_time_semantics"] = "RELIABLE_HISTORICAL_CONFIRMATION"
                changed = True
            for field, value in {"historical_fact_adopted_at": adoption_at, "executed_at": executed_at, "executed_at_beijing": executed_at, "market_date": market_date, "account_updated_at": raw.get("account_updated_at"), "amount": raw.get("gross_amount"), "fee_amount": raw.get("fee_amount"), "fee": raw.get("fee_amount"), "fee_status": raw.get("fee_status"), "source": raw.get("source"), "source_type": raw.get("source_type") or "user_confirmed_historical_fact", "source_period": request.get("source_period") or "2026-07-13..2026-09-15", "historical_execution_time_preserved": True, "historical_backfill": True}.items():
                if value not in (None, "") and existing.get(field) != value:
                    existing[field] = value
                    changed = True
            if changed:
                atomic_json_write(path, existing)
                enriched += 1
            continue
        event = {
            "event_id": event_id, "idempotency_key": key, "event_type": "HISTORICAL_BACKFILL_TRADE",
            "historical_backfill": True, "code": code, "side": side, "quantity": quantity, "price": price,
            "executed_at": executed_at, "executed_at_beijing": executed_at,
            "confirmed_at_beijing": confirmed_at or adoption_at, "historical_fact_adopted_at": adoption_at, "confirmation_time_semantics": "RELIABLE_HISTORICAL_CONFIRMATION" if confirmed_at else "CANONICAL_ADOPTION_TIME", "market_date": market_date,
            "account_updated_at": raw.get("account_updated_at"), "amount": raw.get("gross_amount", raw.get("amount")),
            "fee": raw.get("fee", raw.get("fee_amount")), "fee_amount": raw.get("fee_amount"), "fee_status": raw.get("fee_status"), "name": raw.get("name"),
            "source": raw.get("source") or "USER_CONFIRMED_HISTORICAL_SCREENSHOT",
            "source_type": raw.get("source_type") or "user_confirmed_historical_fact",
            "source_period": request.get("source_period") or "2026-07-13..2026-09-15",
            "historical_execution_time_preserved": True,
            "source_confidence": raw.get("source_confidence") or "USER_CONFIRMED",
            "execution_status": "EXECUTED", "replay_semantics": "FACT_ENRICHMENT_ONLY",
        }
        atomic_json_write(path, event)
        created += 1
    acquisition = request.get("acquisition")
    if acquisition:
        if not isinstance(acquisition, dict) or str(acquisition.get("code")) != "301689":
            raise ValueError("invalid acquisition contract")
        aid = str(acquisition.get("event_id") or "HISTORICAL_ACQUISITION_20260901_301689_500")
        apath = trade_dir / f"{aid}.json"
        if not apath.exists():
            atomic_json_write(apath, {
                "event_id": aid, "event_type": "IPO_ALLOTMENT_ACQUISITION",
                "historical_backfill": True, "asset_type": "STOCK", "code": "301689",
                "quantity": 500, "price": 16.0, "market_date": "2026-09-01",
                "executed_at": acquisition.get("executed_at") or "2026-09-01T00:00:00+08:00",
                "confirmed_at_beijing": acquisition.get("confirmed_at_beijing") or adoption_at,
                "historical_fact_adopted_at": adoption_at,
                "confirmation_time_semantics": "RELIABLE_HISTORICAL_CONFIRMATION" if acquisition.get("confirmed_at_beijing") else "CANONICAL_ADOPTION_TIME",
                "source_type": acquisition.get("source_type") or "user_confirmed_historical_fact",
                "source_period": request.get("source_period") or "2026-07-13..2026-09-15",
                "historical_execution_time_preserved": True,
                "lot_source": "confirmed_settlement_obligation",
                "source": acquisition.get("source") or "USER_CONFIRMED_HISTORICAL_SCREENSHOT",
                "execution_status": "ACQUIRED",
            })
            created += 1
        for path in trade_dir.glob("*.json"):
            event = load_json(path)
            if (str(event.get("code") or "") != "301689"
                    or str(event.get("side") or "").upper() != "SELL"
                    or safe_float(event.get("quantity")) != 500.0):
                continue
            if event.get("lot_source_event_id") != aid:
                event["lot_source_event_id"] = aid
                event["lot_source_relation"] = "ACQUISITION_TO_SELL"
                atomic_json_write(path, event)
                enriched += 1
    return {"ok": True, "ingress_mode": "HISTORICAL_BACKFILL", "created": created, "metadata_enriched": enriched, "current_account_mutated": False, "current_state_mutated": False}

def account_fact_is_older(prior: dict, supplied: dict) -> bool:
    # Compare the broker observation, not the later upload/receipt clock.
    old_time = parse_time(prior.get("account_snapshot_observed_at") or prior.get("updated_at"))
    new_time = parse_time(supplied.get("source_snapshot_time_beijing")
                          or supplied.get("account_snapshot_observed_at")
                          or supplied.get("broker_displayed_at_beijing")
                          or supplied.get("account_screenshot_captured_at_beijing")
                          or supplied.get("updated_at"))
    return bool(old_time and new_time and new_time < old_time)




def apply_trade_derived_account_state(prior: dict, merged: dict, trades: list[dict]) -> dict:
    """Apply only deterministic, idempotent state derivable from confirmed trades."""
    result = json.loads(json.dumps(merged or {}))
    prior_trades = prior.get("confirmed_trades") or [] if isinstance(prior, dict) else []
    prior_ids = {str(item.get("event_id") or item.get("idempotency_key") or "") for item in prior_trades if isinstance(item, dict)}
    derived_ids = set((prior.get("trade_derived_state") or {}).get("applied_trade_ids") or []) if isinstance(prior, dict) else set()
    net_cash_delta = 0.0
    applied = []
    fee_pending = False
    positions = result.setdefault("positions", [])
    by_code = {str(item.get("code") or ""): item for item in positions if isinstance(item, dict)}
    for trade in trades or []:
        if not isinstance(trade, dict):
            continue
        event_id = str(trade.get("event_id") or trade.get("idempotency_key") or "").strip()
        if event_id and event_id in derived_ids:
            continue
        code = str(trade.get("code") or "").strip()
        side = str(trade.get("side") or "").upper().strip()
        quantity = float(trade.get("quantity") or 0)
        price = float(trade.get("price") or 0)
        amount = float(trade.get("amount") or quantity * price)
        if not code or quantity <= 0 or price < 0 or side not in {"BUY", "SELL"}:
            continue
        # Broker screenshot adapters may assign different event IDs to the
        # same confirmed fill. Do not apply an already-canonical fill twice.
        duplicate_fill = any(
            _compatible_broker_ids(trade, item)
            and str(item.get("code") or item.get("security_code") or "").strip() == code
            and str(item.get("side") or item.get("action") or "").upper().strip() == side
            and float(item.get("quantity") or 0) == quantity
            and float(item.get("price") or 0) == price
            and (
                not str(trade.get("executed_at") or trade.get("executed_at_beijing") or "").strip()
                or not str(item.get("executed_at") or item.get("executed_at_beijing") or "").strip()
                or str(trade.get("executed_at") or trade.get("executed_at_beijing"))
                == str(item.get("executed_at") or item.get("executed_at_beijing"))
            )
            for item in prior_trades
            if isinstance(item, dict)
        )
        if duplicate_fill:
            continue
        fee = trade.get("fee_amount")
        fee_known = isinstance(fee, (int, float))
        fee_value = float(fee) if fee_known else 0.0
        fee_pending = fee_pending or not fee_known
        net_cash_delta += (-(amount + fee_value) if side == "BUY" else amount - fee_value)
        row = by_code.get(code)
        if row is None:
            row = {"code": code, "name": trade.get("name") or code, "asset_type": trade.get("asset_type") or "ETF", "quantity": 0, "available_quantity": 0, "cost": 0.0}
            positions.append(row)
            by_code[code] = row
        old_qty = float(row.get("quantity") or 0)
        old_cost = float(row.get("cost") or 0)
        if side == "BUY":
            new_qty = old_qty + quantity
            row["cost"] = round((old_qty * old_cost + amount + fee_value) / new_qty, 6) if new_qty else 0.0
            row["quantity"] = int(new_qty) if new_qty.is_integer() else new_qty
            # ETF purchases are not assumed available for same-day sale.
        else:
            if quantity > old_qty:
                raise ValueError(f"trade-derived position oversell: {code} sells {quantity} but holds {old_qty}; provide complete broker holdings")
            new_qty = old_qty - quantity
            row["quantity"] = int(new_qty) if new_qty.is_integer() else new_qty
            available = float(row.get("available_quantity") or 0)
            row["available_quantity"] = int(max(0.0, available - quantity)) if max(0.0, available - quantity).is_integer() else max(0.0, available - quantity)
        applied.append(event_id or f"{code}:{side}:{quantity}:{price}")
    if applied:
        cash = result.get("cash")
        if isinstance(cash, (int, float)):
            derived_cash = round(float(cash) + net_cash_delta, 2)
            result["cash"] = derived_cash
            # A confirmed trade changes usable cash even when the fee is
            # not shown in the screenshot. Keep the cash fact explicitly gross
            # pending fees, but always derive deployable cash from the new cash
            # and the canonical settlement reserve.
            result["available_cash"] = derived_cash
            reserved = float(result.get("reserved_cash_for_settlement") or 0.0)
            result["deployable_cash"] = round(max(derived_cash - reserved, 0.0), 2)
            result["deployable_cash_before_settlement"] = derived_cash
            if fee_pending:
                result["cash_derived_before_unconfirmed_fees"] = derived_cash
                result["cash_fact_status"] = "DERIVED_GROSS_PENDING_FEES"
                result["cash_fact_source"] = "confirmed_trades_plus_prior_cash_before_fees"
                result["cash_precision"] = "GROSS_BEFORE_UNCONFIRMED_FEES"
            else:
                result.pop("cash_derived_before_unconfirmed_fees", None)
                result["cash_fact_status"] = "DERIVED_FROM_CONFIRMED_TRADE"
                result["cash_fact_source"] = "confirmed_trades_plus_prior_cash"
                result["cash_precision"] = "NET_AFTER_CONFIRMED_FEES"
        else:
            result["cash_fact_status"] = "UNKNOWN"
            result["available_cash"] = None
            result["deployable_cash"] = None
        # The prior broker valuation is not a new account snapshot. Keep
        # its values as last-observed, never label them newly confirmed.
        result["account_summary_status"] = "LAST_BROKER_SNAPSHOT_AFTER_TRADE"
        result["account_summary_as_of_beijing"] = prior.get("account_snapshot_observed_at") or prior.get("updated_at")
        result["trade_derived_state"] = {"status": "APPLIED", "applied_trade_ids": sorted(derived_ids | set(applied)), "fields": ["positions.quantity", "positions.available_quantity", "positions.cost", "cash"], "market_fields_unchanged": True, "fee_status": "PENDING_CONFIRMATION" if fee_pending else "CONFIRMED", "cash_precision": "GROSS_BEFORE_UNCONFIRMED_FEES" if fee_pending else "NET_AFTER_CONFIRMED_FEES"}
    return result

def write_intraday_trade_overlay(account: dict, request: dict, trades: list[dict]) -> None:
    """Persist the current-position overlay produced by confirmed intraday trades."""
    if str(request.get("request_type") or "").upper() != "TRADE_FACT_REFRESH":
        return
    path = ROOT / "data" / "state" / "intraday_trade_overlay.json"
    atomic_json_write(path, {
        "schema_version": "1.0",
        "status": "ACTIVE",
        "source": "BROKER_TRADE_SCREENSHOT",
        "updated_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "base_account_updated_at": account.get("updated_at"),
        "applied_trade_event_ids": [str(item.get("event_id") or "") for item in trades if isinstance(item, dict)],
        "positions": json.loads(json.dumps(account.get("positions") or [])),
        "cash_status": "UNKNOWN_OR_DERIVED_PENDING_FEES",
        "account_summary_status": "NOT_CONFIRMED_BY_TRADE_SCREENSHOT",
    })


def archive_trade_timing(event: dict) -> str:
    """Display execution and confirmation as separate human-readable facts."""
    execution = next(
        (str(event[key]).strip() for key in
         ("executed_at_beijing", "executed_at", "trade_time_beijing", "trade_time")
         if event.get(key) and str(event[key]).strip()),
        "",
    )
    confirmation = str(event.get("confirmed_at_beijing") or "").strip()
    # Legacy ingress can copy confirmation into the execution field. Without
    # independent evidence, equality does not establish an exact fill time.
    execution_label = execution if execution and execution != confirmation else "未独立确认"
    return f"成交时间 {execution_label}（确认时间 {confirmation or '未记录'}）"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("request_path")
    parser.add_argument("--formal-replay-source-commit", default="")
    parser.add_argument("--formal-replay-dwp-commit", default="")
    args = parser.parse_args()
    forensic_historical_replay = bool(str(args.formal_replay_source_commit or "").strip()) and os.environ.get("ETF_FORMAL_REPLAY_FORENSIC") == "1"
    reset_formal_replay_forensic_trace(forensic_historical_replay)
    raw_request_path = Path(str(args.request_path or "").strip())
    # The workflow may pass either the repository-relative ingress path or the
    # absolute path after its execution-time-main reset/recovery step. Resolve
    # both forms through the same root boundary; never allow an outside path.
    req_path = (raw_request_path if raw_request_path.is_absolute() else ROOT / raw_request_path).resolve()
    if req_path == ROOT or ROOT not in req_path.parents or not req_path.is_file():
        raise RuntimeError("invalid state sync request path")
    request = load_json(req_path)
    request["_ingress_path"] = str(req_path.relative_to(ROOT)).replace("\\\\", "/")

    # Scheduled Review actors may omit the derived scenario field even though
    # the canonical request type and formal fact type identify it
    # deterministically. Normalize only this registered ingress; do not infer
    # identity from task names, timestamps, or historical objects.
    if (
        str(request.get("request_type") or "").strip().upper()
        == "SCHEDULED_REVIEW_COMPLETION"
        and not str(request.get("interaction_scenario") or "").strip()
    ):
        scenario_by_fact_type = {
            "FORMAL_POST_CLOSE_REVIEW": "POST_CLOSE_REVIEW",
            "FORMAL_SCHEDULED_TRADE_REVIEW": "SCHEDULED_TRADE_REVIEW",
            "FORMAL_SCHEDULED_SYSTEM_REVIEW": "SCHEDULED_SYSTEM_REVIEW",
            "FORMAL_MIDDAY_REVIEW": "MIDDAY_REVIEW",
        }
        fact_type = str(request.get("formal_fact_type") or "").strip().upper()
        scenario = scenario_by_fact_type.get(fact_type)
        if not scenario:
            raise ValueError(
                "scheduled review completion requires a registered interaction_scenario"
            )
        request["interaction_scenario"] = scenario

    _validate_formal_completion_identity(request)

    # New Formal Decision identities must not bypass the structured Business
    # Decision Source ingress. Historical legacy completion artifacts remain
    # readable/replayable, but a legacy envelope whose parent request was
    # created after the production cutover is rejected at the canonical
    # state-sync gateway even if a caller bypasses the CLI builder.
    legacy_manual_completion = (
        str(request.get("request_type") or "").strip().upper() == "STATE_SYNC_ONLY"
        and str(request.get("source") or "").strip().upper() == "CHATGPT_MANUAL_FORMAL_COMPLETION"
        and str(request.get("formal_fact_type") or "").strip().upper() == "FORMAL_DECISION"
    )
    if legacy_manual_completion:
        parent_id = str(request.get("parent_request_id") or "").strip()
        parent_path = ROOT / "requests" / "live_snapshot" / f"{parent_id}.json"
        parent = load_json(parent_path) if parent_id and parent_path.exists() else {}
        parent_requested = str(parent.get("requested_at_beijing") or request.get("requested_at_beijing") or "").strip()
        production_cutover = "2026-09-25T17:17:43+08:00"
        if parent_requested and parent_requested >= production_cutover:
            raise ValueError(
                "new Formal Decision legacy completion bypass is forbidden; "
                "use BUSINESS_DECISION_SOURCE with structured decision_response"
            )

    # Formal Decision completion is the frozen, request-bound Scheduled Review
    # handoff. New live completions are self-contained and must not depend on a
    # BUSINESS_DECISION_SOURCE/BDS artifact. Historical BDS replay is handled by
    # the explicit source_dispatch path below and is not part of live completion.
    original_source_dispatch = str(request.get("request_type") or "").strip().upper() == BUSINESS_DECISION_SOURCE
    completion_dispatch = is_formal_decision_completion(request)
    if completion_dispatch:
        request.setdefault("parent_request_id", str(request.get("request_id") or "").strip())
        recorded, idempotent, event_path = record_formal_decision_report_event(request)
        print(json.dumps({
            "ok": True,
            "request_id": request.get("request_id"),
            "decision_id": request.get("decision_id"),
            "formal_decision_event": True,
            "canonical_publication": event_path,
            "idempotent_replay": idempotent,
            "bds_required": False,
        }, ensure_ascii=False))
        return 0

    # Explicit Business Decision Source dispatch. The ingress file itself is
    # the immutable durable Source artifact; projection only occurs after the
    # Phase 1 gate and never calls decision logic or refreshes market facts.
    source_dispatch = str(request.get("request_type") or "").strip().upper() == BUSINESS_DECISION_SOURCE
    source_fingerprint_value = ""
    source_reply_ready = False
    if source_dispatch:
        parent_id = str(request.get("parent_request_id") or "").strip()
        if not parent_id or any(part in parent_id for part in ("/", "\\", "..")):
            raise ValueError("business decision source requires a safe parent Formal Decision request")
        parent_path = ROOT / "requests" / "live_snapshot" / f"{parent_id}.json"
        if not parent_path.exists():
            raise ValueError("business decision source parent Formal Decision request is not durable")
        parent_request = load_json(parent_path)
        if str(parent_request.get("request_id") or "").strip() != parent_id:
            raise ValueError("business decision source parent request identity mismatch")

        replay_source_commit = str(args.formal_replay_source_commit or "").strip()
        if replay_source_commit:
            if not re.fullmatch(r"[0-9a-fA-F]{40}", replay_source_commit):
                raise ValueError("formal replay source commit must be a full commit SHA")
            request_rel = str(req_path.relative_to(ROOT)).replace("\\\\", "/")
            historical_source = subprocess.run(
                ["git", "show", f"{replay_source_commit}:{request_rel}"],
                cwd=ROOT, capture_output=True, text=True, check=False,
            )
            if historical_source.returncode != 0 or historical_source.stdout.encode("utf-8") != req_path.read_bytes():
                raise ValueError("formal replay source bytes must match the immutable source-introduction commit")
            replay_dwp_commit = str(args.formal_replay_dwp_commit or replay_source_commit).strip()
            historical_query = subprocess.run(
                ["git", "show", f"{replay_dwp_commit}:data/state/query_context.json"],
                cwd=ROOT, capture_output=True, text=True, check=False,
            )
            if historical_query.returncode != 0 or not historical_query.stdout.strip():
                raise ValueError("formal replay DWP commit is missing historical request-bound query_context")
            query_context = json.loads(historical_query.stdout)
            decision_fact_pack = query_context.get("decision_fact_pack") or {}
            historical_account = decision_fact_pack.get("account_fact")
            if not isinstance(historical_account, dict) or not historical_account:
                raise ValueError("formal replay DWP commit is missing request-bound account fact")
            request["_historical_replay"] = True
            request["_historical_account_fact"] = json.loads(json.dumps(historical_account))
            # Keep discovery eligibility bound to the same immutable DWP context;
            # execution-time query_context may belong to a later request.
            request["_historical_query_context"] = query_context
        else:
            query_path = ROOT / "data" / "state" / "query_context.json"
            query_context = load_json(query_path) if query_path.exists() else {}
        packet = query_context.get("decision_fact_pack") or {}
        trigger = packet.get("trigger") or {}
        if str(trigger.get("request_id") or "").strip() != parent_id:
            # BUSINESS_DECISION_SOURCE is itself the durable actor handoff.  The
            # workflow may reset the workspace to latest main after the
            # request-bound query_context was produced; in that case the
            # execution-time projection must recover the same DWP from this
            # immutable BDS instead of accepting a later/empty DWP or failing
            # on a workspace-handoff artifact.  This is not a new request,
            # refresh, fact producer, or decision identity.
            bds_dwp = request.get("decision_work_package")
            request_type = str(request.get("request_type") or "").upper()
            if request_type == BUSINESS_DECISION_SOURCE and isinstance(bds_dwp, dict) and bds_dwp.get("problem_graph"):
                recovered_packet = dict(packet) if isinstance(packet, dict) else {}
                recovered_trigger = dict(trigger) if isinstance(trigger, dict) else {}
                recovered_trigger["request_id"] = parent_id
                recovered_packet["trigger"] = recovered_trigger
                recovered_packet["decision_work_package"] = json.loads(json.dumps(bds_dwp))
                query_context = dict(query_context) if isinstance(query_context, dict) else {}
                query_context["decision_fact_pack"] = recovered_packet
                packet = recovered_packet
                trigger = recovered_trigger
                request["_dwp_recovered_from_durable_bds"] = True
            else:
                qualifier = "historical" if replay_source_commit else "current"
                raise ValueError(f"business decision source requires {qualifier} request-bound Decision Work Package")
        if forensic_historical_replay:
            emit_formal_replay_forensic_fingerprint("A_HISTORICAL_PACKET", obj=packet, dwp=packet.get("decision_work_package"), object_type="query_context.decision_fact_pack", provenance=f"historical_query_context:{replay_dwp_commit}", historical=True)
            emit_formal_replay_forensic_fingerprint("B_PACKET_DWP", obj=packet, dwp=packet.get("decision_work_package"), object_type="packet.decision_work_package", provenance=f"historical_query_context:{replay_dwp_commit}", historical=True)
        # Historical replay is provenance-bound: only the DWP loaded from the
        # explicitly selected historical query_context may define the problem graph.
        # A request-local/current DWP must never override that PIT boundary.
        if replay_source_commit:
            decision_work_package = packet.get("decision_work_package") or {}
        else:
            decision_work_package = request.get("decision_work_package") or packet.get("decision_work_package") or {}
        if not isinstance(decision_work_package, dict) or not decision_work_package.get("problem_graph"):
            raise ValueError("business decision source Decision Work Package is missing")
        if forensic_historical_replay:
            emit_formal_replay_forensic_fingerprint("C_REQUEST_DWP_FREEZE", obj=request, dwp=decision_work_package, object_type="request.decision_work_package", provenance=f"historical_query_context:{replay_dwp_commit}", historical=True)
        # Freeze the already-validated request-bound opportunity domain onto the
        # in-memory ingress object. record_formal_decision() must validate the
        # deterministic projection against the exact DWP that produced it,
        # including REJECTed Discovery evaluation inputs, rather than falling
        # back to the later post-disposition Observation set.
        request["decision_work_package"] = json.loads(json.dumps(decision_work_package))

        supplied_decision = request.get("formal_decision")
        source_payload = dict(supplied_decision) if isinstance(supplied_decision, dict) else {}
        # Preserve the request-bound DWP in the durable BDS. The source
        # payload is the child handoff, but its validation and completion
        # recovery require the exact work package that produced the answer.
        source_payload["decision_work_package"] = json.loads(json.dumps(decision_work_package))
        # BUSINESS_DECISION_SOURCE carries Formal ingress identity at the top level.\n        # Preserve it when projecting the internal source payload; otherwise the\n        # validator sees an empty formal_entry_source even though the durable BDS\n        # is correctly bound to the actual entry.\n        for identity_field in (\n            "formal_entry_source",\n            "entry_mode",\n            "task_id",\n            "task_run_id",\n            "occurrence_id",\n        ):\n            if identity_field in request:\n                source_payload.setdefault(identity_field, request.get(identity_field))\n        current_context = query_context.get("current") or {}
        source_payload.setdefault("request_id", str(request.get("request_id") or f"{parent_id}__business_decision_source"))
        source_payload.setdefault("parent_request_id", parent_id)
        source_payload.setdefault("decision_id", str(request.get("decision_id") or f"{parent_id}_decision"))
        source_payload.setdefault("consumed_snapshot", str(request.get("consumed_snapshot") or current_context.get("latest_snapshot") or ""))
        source_payload.setdefault("requested_at_beijing", parent_request.get("requested_at_beijing") or parent_request.get("request_time_beijing"))
        source_payload.setdefault("market_date", query_context.get("market_date") or parent_request.get("market_date"))
        source_payload.setdefault("data_as_of_beijing", query_context.get("generated_at_beijing") or source_payload.get("requested_at_beijing"))
        source_payload["request_type"] = BUSINESS_DECISION_SOURCE
        decision_response = request.get("decision_response")
        request_presentation = request.get("presentation_content")
        response_presentation = (
            decision_response.get("presentation_content")
            if isinstance(decision_response, dict)
            else None
        )
        supplied_presentations = [
            value for value in (request_presentation, response_presentation)
            if value not in (None, "")
        ]
        if supplied_presentations and len(set(str(value) for value in supplied_presentations)) != 1:
            raise ValueError("formal presentation content conflicts across request entry points")
        presentation_content = (
            response_presentation
            if response_presentation not in (None, "")
            else request_presentation
        )
        # A Business Decision Source without the frozen user-visible body is
        # not a valid Formal Decision completion input.  Do not publish a
        # half-complete decision event that notification_center cannot safely
        # consume.
        if presentation_content in (None, ""):
            raise ValueError(
                "business decision source requires frozen presentation_content"
            )
        if presentation_content not in (None, ""):
            source_payload["presentation_content"] = presentation_content
            binding = request.get("presentation_binding")
            source_payload["presentation_binding"] = (
                dict(binding) if isinstance(binding, dict) else {}
            )
            source_payload["presentation_binding"]["full_content"] = presentation_content
            nested = source_payload.get("decision_response")
            if not isinstance(nested, dict):
                nested = {}
            nested["presentation_content"] = presentation_content
            source_payload["decision_response"] = nested
            request["presentation_content"] = presentation_content
        if isinstance(supplied_decision, dict) and supplied_decision:
            # A pre-shaped formal_decision is only legitimate for an explicitly
            # selected historical forensic replay. Current production ingress
            # must always project actor answers through the request-bound DWP.
            # Otherwise numeric/positional answers can bypass the problem_id
            # coverage contract and still reach the canonical writer.
            if not forensic_historical_replay:
                raise ValueError(
                    "current Business Decision Source ingress must use "
                    "actor-only decision_response keyed by request-bound problem_id"
                )
            source_payload = source_payload
        else:
            if not isinstance(decision_response, dict):
                raise ValueError("business decision source requires actor-only structured decision_response")
            source_payload = project_decision_response(source_payload, decision_response, decision_work_package, forensic_historical_replay=forensic_historical_replay)
            # The projection builder returns a canonical source object, but
            # ingress identity belongs to the immutable request envelope. Keep
            # that identity bound across the same-run projection boundary;
            # otherwise the downstream source validator sees an anonymous
            # source even though the parent request carried a valid Formal
            # entry/source mapping.
            for identity_field in (
                "formal_entry_source",
                "entry_mode",
                "task_id",
                "task_run_id",
                "occurrence_id",
            ):
                if identity_field in request:
                    source_payload[identity_field] = request.get(identity_field)
            for canonical_field in (
                "opportunity_status",
                "continued_holding_opportunity_cost",
                "decision_evidence_consumption",
            ):
                if request.get(canonical_field) not in (None, "", [], {}):
                    source_payload[canonical_field] = request.get(canonical_field)
        # Resolve and validate the exact request-bound PIT snapshot before
        # projecting the Business Decision Source. This path previously used
        # snapshot_rel/snapshot without selecting them, so a valid manual
        # Formal Decision could fail with NameError before canonical writing.
        decision_time = str(
            source_payload.get("requested_at_beijing")
            or parent_request.get("requested_at_beijing")
            or parent_request.get("request_time_beijing")
            or ""
        ).strip()
        availability_time = str(
            query_context.get("generated_at_beijing")
            or source_payload.get("data_as_of_beijing")
            or decision_time
            or ""
        ).strip()
        snapshot_rel, snapshot, pit_status = select_point_in_time_snapshot(
            str(source_payload.get("market_date") or "").strip(),
            decision_time,
            availability_time=availability_time,
            consumed_snapshot=str(source_payload.get("consumed_snapshot") or "").strip(),
        )
        if not snapshot_rel:
            raise ValueError(
                "business decision source requires a legal request-bound PIT snapshot: "
                + pit_status
            )
        source_payload["request_bound_fact_binding"] = {
            "snapshot_id": snapshot_rel,
            "market_date": str(snapshot.get("market_date") or market_date or "").strip(),
            "market_phase": str(snapshot.get("market_phase") or "").strip(),
            "captured_at": str(snapshot.get("captured_at_beijing") or snapshot.get("captured_at") or "").strip(),
            "pit_status": pit_status,
        }
        source = validate_source(
            source_payload,
            expected_snapshot=str(request.get("consumed_snapshot") or source_payload.get("consumed_snapshot") or "").strip(),
            expected_market_date=str(snapshot.get("market_date") or market_date or "").strip(),
            expected_market_phase=str(snapshot.get("market_phase") or "").strip(),
            expected_captured_at=str(snapshot.get("captured_at_beijing") or snapshot.get("captured_at") or "").strip(),
        )
        # Bind the selected request-bound DWP only after Source identity and
        # fingerprinting.  It is validation context, not mutable Source
        # business content, so replay/idempotency fingerprints remain stable.
        source = freeze_source_work_package(source, decision_work_package)
        source_fingerprint_value = source["fingerprint"]
        if forensic_historical_replay:
            emit_formal_replay_forensic_fingerprint("D_SOURCE_BINDING", obj=source, dwp=source.get("decision_work_package"), object_type="business_decision_source.bound", provenance=f"historical_query_context:{replay_dwp_commit}", source_fingerprint_value=source_fingerprint_value, historical=True)
        source_reply_ready = True
        request["_business_decision_source"] = source
        request["_source_fingerprint"] = source_fingerprint_value
        # Deterministic projection only: no new facts, ranking, or investment
        # judgment is introduced by this branch.
        projected = build_formal_completion_from_source(source)
        projected.pop("request_type", None)
        projected.pop("source_type", None)
        projected.pop("source_durable", None)
        projected.pop("reply_ready", None)
        projected.pop("projection_status", None)
        projected.pop("fingerprint", None)
        request["formal_decision"] = projected
        _persist_formal_opportunity_projection(ROOT, source)
    if original_source_dispatch:
        print(json.dumps({"ok": True, "request_id": request.get("request_id"), "business_decision_source_persisted": True, "completion_required": True}, ensure_ascii=False))
        return 0
    system_review_recorded, system_review_idempotent = record_scheduled_system_review(request)
    if system_review_recorded:
        result = {"ok": True, "request_id": request.get("request_id"), "system_review_completion": True, "idempotent_replay": system_review_idempotent, "canonical_publication": "events/reviews/system_" + str(((request.get("presentation_binding") or {}).get("task_run_id") or request.get("task_run_id") or request.get("request_id") or (request.get("presentation_binding") or {}).get("request_id") or "")).strip() + ".json"}
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if str(request.get("ingress_mode") or "").upper() == "HISTORICAL_BACKFILL":
        result = process_historical_backfill_request(request)
        result.update({
            "request_id": request.get("request_id"),
            "trade_event_recorded": True,
            "account_sync_status": "NOT_APPLICABLE",
            "canonical_ingress_state": CANONICAL_INGRESS_SUBMITTED,
            "canonical_ingress_failure_reason": "",
            "source_dispatch": source_dispatch,
            "source_durable": bool(source_dispatch),
            "source_immutable": bool(source_dispatch),
            "source_fingerprint": source_fingerprint_value,
            "reply_ready": source_reply_ready,
        })
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    canonical_ingress_contract = canonical_ingress_contract_for_request(request)
    from trade_representation_overlap import filter_and_guard
    trades = filter_and_guard(ROOT,_request_trade_events(request))
    prior_account = load_json(ACCOUNT) if ACCOUNT.exists() else {}
    supplied_account = request.get("account_fact")
    existing_trades = []
    for trade in trades:
        confirmed_at = (
            trade.get("confirmed_at_beijing") or request.get("requested_at_beijing")
            or trade.get("executed_at") or prior_account.get("updated_at")
        )
        replay_key = _trade_idempotency_key(trade, confirmed_at)
        existing = _find_existing_trade(trade, confirmed_at, replay_key)
        existing_trades.append(existing)
        if request.get("account_fact") is None and existing is None:
            if str(request.get("request_type") or "").upper() == "TRADE_FACT_REFRESH":
                supplied_account = supplied_account or {
                    "source": request.get("source") or "BROKER_TRADE_SCREENSHOT",
                    "updated_at": request.get("account_updated_at") or request.get("requested_at_beijing"),
                }
            else:
                supplied_account = _apply_trade_to_account(supplied_account or prior_account, trade)
    with account_snapshot_transaction(ROOT):
        account_sync_status = "NOT_APPLICABLE"
        if is_broker_screenshot_request(request) and not isinstance(supplied_account, dict) and not trades:
            result = {
                "ok": False,
                "request_id": request.get("request_id"),
                "interaction_scenario": request.get("interaction_scenario"),
                "status": "NO_ACCOUNT_FACT",
                "account_sync_status": "ACCOUNT_SYNC_NOT_PERFORMED",
                "canonical_ingress_state": canonical_ingress_contract["terminal_state"],
                "canonical_ingress_failure_reason": canonical_ingress_contract["reason"],
                "dashboard_updated": False,
                "detail": "Broker screenshot request has no request-scoped account_fact; market success must not be treated as account sync success.",
            }
            print(json.dumps(result, ensure_ascii=False))
            return 1
        if (
            canonical_ingress_contract["required"]
            and canonical_ingress_contract["terminal_state"] == CANONICAL_INGRESS_FAILED_EXPLICITLY
            and canonical_ingress_contract["reason"] != "missing_account_fact"
        ):
            print(json.dumps({
                "ok": False,
                "status": "CANONICAL_INGRESS_FAILED_EXPLICITLY",
                "canonical_ingress_state": canonical_ingress_contract["terminal_state"],
                "canonical_ingress_failure_reason": canonical_ingress_contract["reason"],
                "request": str(req_path.relative_to(ROOT)).replace("\\", "/"),
            }, ensure_ascii=False, indent=2, sort_keys=True))
            return 1

        supplied_account, normalized_non_security_asset_count = normalize_broker_account_fact_ingress(request, supplied_account)
        broker_shape_error = validate_broker_account_fact_ingress(request, supplied_account)
        if broker_shape_error:
            print(json.dumps({
                "ok": False,
                "request_id": request.get("request_id"),
                "status": "BROKER_ACCOUNT_FACT_SCHEMA_INVALID",
                "account_sync_status": "ACCOUNT_SYNC_NOT_PERFORMED",
                "canonical_ingress_state": CANONICAL_INGRESS_FAILED_EXPLICITLY,
                "canonical_ingress_failure_reason": "broker_account_fact_schema_invalid",
                "dashboard_updated": False,
                "detail": broker_shape_error,
            }, ensure_ascii=False))
            return 1

        if isinstance(supplied_account, dict):
            supplied_fact = request.get("account_fact") if isinstance(request.get("account_fact"), dict) else {}
            supplied_positions = supplied_fact.get("positions")
            trade_refresh = str(request.get("request_type") or "").strip().upper() == "TRADE_FACT_REFRESH"
            final_positions = _has_final_broker_positions(supplied_fact)
            incoming_account = supplied_account
            supplied_account = merge_account_fact(prior_account, supplied_account)
            # A broker holdings snapshot is the authoritative final position
            # state for the securities it contains. Preserve merged account
            # metadata, but never let a previously polluted position ledger
            # override the newly supplied snapshot quantities.
            if isinstance(supplied_positions, list) and final_positions:
                supplied_account["positions"] = json.loads(json.dumps(supplied_positions))
            if str(request.get("request_type") or "").strip().upper() == "TRADE_FACT_REFRESH":
                # When broker evidence already contains the final visible
                # holdings snapshot, record confirmed fills but do not replay
                # them as an additional position/cash delta. Replay is only
                # valid for trade-only requests without a holdings snapshot.
                if not final_positions:
                    # Partial position observations cannot replace the prior
                    # ledger or be counted a second time as trade deltas.
                    partial_rows = (supplied_fact.get("positions") or []
                                    if str(supplied_fact.get("positions_completeness") or "").upper() != "CARRY_FORWARD_PLUS_CONFIRMED_TRADE_DELTA" else [])
                    supplied_account["positions"] = json.loads(json.dumps(prior_account.get("positions") or []))
                    new_trades = [trade for trade, existing in zip(trades, existing_trades) if existing is None]
                    supplied_account = apply_trade_derived_account_state(prior_account, supplied_account, new_trades)
                    by_code = {str(r.get("code")): r for r in supplied_account["positions"]}
                    for observed in partial_rows or []:
                        target = by_code.get(str(observed.get("code"))) or {}
                        if observed.get("quantity") is not None and float(observed["quantity"]) != float(target.get("quantity") or 0):
                            raise ValueError("partial broker holdings disagree with derived trade quantity")
                # Canonical account_fact is the projection owner; a second
                # unbound overlay can resurrect a rejected or older snapshot.
            # Cash and settlement are canonical account facts, not transport
            # aliases. Re-derive deployable cash from the post-merge cash and
            # the canonical reserve after every trade refresh, including a
            # refresh carrying a complete holdings snapshot.
            supplied_account = _canonicalize_settlement_account(supplied_account)
            # TRADE_FACT_REFRESH carries a confirmed-trade envelope, not an
            # account snapshot status.  After deterministic derivation the
            # resulting account fact is the canonical valid projection; do not
            # let the transport marker CONFIRMED block persistence.
            if str(request.get("request_type") or "").strip().upper() == "TRADE_FACT_REFRESH":
                supplied_account["status"] = "VALID"
            else:
                supplied_account.setdefault("status", "VALID")
            supplied_account.setdefault("validity_mode", "EVENT_DRIVEN_CARRY_FORWARD")
            has_observation = bool(isinstance(supplied_positions, list) or
                                   any(incoming_account.get(k) is not None for k in ("total_asset", "cash", "stock_market_value")))
            if has_observation and account_fact_is_older(prior_account, incoming_account):
                account_sync_status = "STALE_ACCOUNT_FACT_IGNORED"
            else:
                # Use the canonicalized event history returned by merge_account_fact:
                # it may have upgraded a previously unresolved IPO registration.
                prior_events = supplied_account.get("account_change_events_after_confirmed_at") or []
                new_events = _account_change_events(prior_account, supplied_account, request, trades)
                known = {str(x.get("idempotency_key") or x.get("event_id") or "") for x in prior_events}
                supplied_account["account_change_events_after_confirmed_at"] = prior_events + [x for x in new_events if str(x.get("idempotency_key")) not in known]
                # Final invariant: when the request carries a complete broker
                # holdings snapshot, re-assert those quantities immediately
                # before persistence so no downstream overlay or merge can
                # resurrect a stale canonical quantity.
                if isinstance(supplied_positions, list) and final_positions:
                    supplied_account["positions"] = json.loads(json.dumps(supplied_positions))
                if supplied_account == prior_account:
                    account_sync_status = "ACCOUNT_SYNC_IDEMPOTENT_NOOP"
                else:
                    account_sync_status = "ACCOUNT_FACT_UPDATED"
                    atomic_json_write(ACCOUNT, supplied_account)
        account = load_json(ACCOUNT)
        if account.get("status") != "VALID":
            raise RuntimeError("account_fact is not VALID")
        decision_recorded, decision_id = record_formal_decision(request)
        formal_decision_current = False
        if decision_recorded:
            formal_decision_current, formal_action_changed = project_current_formal_action(
                account, request, decision_id
            )
            if formal_action_changed:
                atomic_json_write(ACCOUNT, account)
        trade_event_recorded = False
        persisted_trade_events = []
        for trade_index, trade in enumerate(trades):
            confirmed_at = trade.get("confirmed_at_beijing") or request.get("requested_at_beijing") or trade.get("executed_at") or account.get("updated_at")
            idempotency_key = _trade_idempotency_key(trade, confirmed_at)
            existing = existing_trades[trade_index] or _find_existing_trade(trade, confirmed_at, idempotency_key)
            incoming_id = str(trade.get("event_id") or "").strip()
            if (
                existing and incoming_id and incoming_id != existing.get("event_id")
                and _broker_fill_identity(trade) is not None
                and _broker_fill_identity(trade) == _broker_fill_identity(existing)
            ):
                # A screenshot-local alias is not new evidence for rewriting
                # the original event's confirmation time or decision binding.
                event, event_id, trade_event_recorded = existing, str(existing["event_id"]), True
            elif existing and audited_item(ROOT,existing):
                event,event_id,trade_event_recorded=existing,str(existing["event_id"]),True
            elif existing:
                event, event_id, trade_event_recorded = existing, str(existing.get("event_id") or ""), True
                # Preserve explicit request evidence on the canonical event even
                # when the economic fill already exists. Never infer a reference.
                original_event = dict(event)
                event = merge_trade_reference_evidence(event, trade)
                # A request-scoped replay may repair an earlier unlinked trade, but
                # never by guessing from the latest account action.  The replay must
                # carry an explicit decision identity or a same-request formal decision.
                explicit_replay_decision_id = str(trade.get("linked_decision_id") or trade.get("decision_id") or decision_id or "").strip()
                if not str(event.get("linked_decision_id") or "").strip() and explicit_replay_decision_id:
                    event["linked_decision_id"] = explicit_replay_decision_id
                # A request-scoped confirmation time is authoritative for an
                # idempotent replay.  Never replace an earlier PIT confirmation with
                # the current account snapshot's updated_at.
                changed = event != original_event
                requested_confirmed_at = str(trade.get("confirmed_at_beijing") or request.get("requested_at_beijing") or trade.get("executed_at") or "").strip()
                if requested_confirmed_at and not str(event.get("confirmed_at_beijing") or "").strip():
                    event["confirmed_at_beijing"] = requested_confirmed_at
                    event["confirmation_date"] = trade.get("confirmation_date") or requested_confirmed_at[:10]
                    if trade.get("execution_date"):
                        event["execution_date"] = trade["execution_date"]
                    event["idempotency_key"] = _trade_idempotency_key(trade, requested_confirmed_at)
                    changed = True
                # Idempotent fee/account replays must also converge stale linkage and
                # attribution written by an older producer; they never create another event.
                link_trade = {
                    **trade,
                    "confirmed_at_beijing": requested_confirmed_at
                    or str(event.get("confirmed_at_beijing") or confirmed_at),
                }
                linked_decision_id = resolve_trade_linked_decision_id(
                    link_trade,
                    decision_id,
                    existing_linked_decision_id=str(event.get("linked_decision_id") or ""),
                )
                if not str(event.get("linked_decision_id") or "").strip() and linked_decision_id:
                    event["linked_decision_id"] = linked_decision_id
                    changed = True
                refreshed_attribution = execution_attribution(event, linked_decision_id)
                refreshed_hypothesis = refreshed_attribution.get("hypothesis_id")
                if (
                    event.get("execution_attribution") != refreshed_attribution
                    or event.get("hypothesis_id") != refreshed_hypothesis
                ):
                    event["execution_attribution"] = refreshed_attribution
                    event["hypothesis_id"] = refreshed_hypothesis
                    changed = True
                if changed:
                    normalize_trade_event_temporal_fields(event)
                    atomic_json_write(ROOT / "events" / "trades" / f"{event_id}.json", event)
            else:
                event_id = _trade_event_id(request, trade, idempotency_key, trade_index, len(trades))
                link_trade = {**trade, "confirmed_at_beijing": confirmed_at}
                linked_decision_id = resolve_trade_linked_decision_id(link_trade, decision_id)
                attribution = execution_attribution(link_trade, linked_decision_id)
                event = {"event_id": event_id, "idempotency_key": idempotency_key, "confirmed_at_beijing": confirmed_at, "executed_at_beijing": trade.get("executed_at_beijing") or trade.get("executed_at") or trade.get("trade_time_beijing") or trade.get("trade_time") or confirmed_at, "account_confirmed_at_beijing": trade.get("account_confirmed_at_beijing"), "execution_date": trade.get("execution_date") or str(trade.get("executed_at_beijing") or trade.get("executed_at") or trade.get("trade_time_beijing") or trade.get("trade_time") or confirmed_at)[:10], "confirmation_date": trade.get("confirmation_date") or str(confirmed_at)[:10], "notification_id": trade.get("notification_id"), "name": trade.get("name"), "code": trade.get("code"), "side": trade.get("side"), "quantity": trade.get("quantity"), "price": trade.get("price"), "amount": trade.get("amount"), "lifecycle": trade.get("lifecycle"), "source": trade.get("source", account.get("source")), "source_confidence": trade.get("source_confidence"), "linked_decision_id": linked_decision_id or None, "hypothesis_id": trade.get("hypothesis_id") or attribution.get("hypothesis_id") or None, "execution_status": "EXECUTED", "execution_attribution": attribution}
                if not event.get("asset_type"):
                    matching = [p for p in account.get("positions", []) if p.get("code") == event.get("code")]
                    if len(matching) == 1 and matching[0].get("asset_type") in {"ETF", "STOCK", "OTHER"}:
                        event["asset_type"] = matching[0]["asset_type"]
                for field in ("broker_execution_id", "fee_amount", "fee_status", *TRADE_REFERENCE_FIELDS):
                    if trade.get(field) is not None and field not in {"linked_decision_id"}:
                        event[field] = trade[field]
                normalize_trade_event_temporal_fields(event)
                event_path = ROOT / "events" / "trades" / f"{event_id}.json"
                event_path.parent.mkdir(parents=True, exist_ok=True)
                atomic_json_write(event_path, event)
                trade_event_recorded = True
            classify_trade_case_state(event)
            initialize_trade_lifecycle_baseline(event)
            validate_trade_cross_chain(event)
            # Always reconcile event-backed human-readable records, including idempotent replay.
            # This repairs a missing archive/CASE line without creating a second trade event.
            sync_trade_archive_projection(event)
            case_line = f"- 待复盘CASE｜{event['confirmed_at_beijing']}｜{event.get('name')}（{event.get('code')}）｜{event.get('side')} {int(event.get('quantity') or 0):,}份/股｜生命周期：{event.get('lifecycle') or '待确认'}｜仅登记真实成交，复盘结论留待盘后形成。"
            upsert_formal_line(ROOT, EXPERIENCE.name, CASE_START, CASE_END, event_id, case_line, before_heading="## 3. 历史研究与专项回测")
            sync_experience_transaction_index(event)
            linked_event_decision_id = str(event.get("linked_decision_id") or "").strip()
            prior_formal_action = account.get("formal_action") or {}
            if linked_event_decision_id:
                decision_path = ROOT / "events" / "decisions" / f"{linked_event_decision_id}.json"
                linked_decision = load_json(decision_path) if decision_path.exists() else {}
                linked_formal = linked_decision.get("formal_decision") if isinstance(linked_decision.get("formal_decision"), dict) else {}
                account["formal_action"] = {
                    **prior_formal_action,
                    "action": linked_formal.get("action") or linked_formal.get("amount_action") or prior_formal_action.get("action") or "",
                    "quantity": linked_formal.get("quantity", prior_formal_action.get("quantity")),
                    "decision_id": linked_event_decision_id,
                    "decision_time": linked_formal.get("decision_time") or linked_formal.get("data_as_of_beijing") or linked_decision.get("decision_time_beijing") or prior_formal_action.get("decision_time"),
                    "source": "CHATGPT_FORMAL_DECISION",
                    "lifecycle": linked_formal.get("lifecycle") or prior_formal_action.get("lifecycle"),
                    "applicable_object": linked_formal.get("candidate_code") or linked_formal.get("code") or linked_decision.get("candidate_code") or prior_formal_action.get("applicable_object") or "",
                    "validity": "ACTIVE",
                    "execution_status": "EXECUTED",
                    "execution_fact_ref": f"events/trades/{event_id}.json",
                    "last_executed_event_id": event_id,
                }
            else:
                account["formal_action"] = {
                    **prior_formal_action,
                    "execution_status": "EXECUTED",
                    "execution_fact_ref": f"events/trades/{event_id}.json",
                    "last_executed_event_id": event_id,
                }
            atomic_json_write(ACCOUNT, account)
            write_trade_review_required(event)
            persisted_trade_events.append((trade, event))

        # Refresh the CURRENT trade mirror only after this request's trade events
        # are durable.  Doing this before the loop leaves CURRENT and downstream
        # trigger construction one confirmed trade behind.
        apply_superseded_trade_corrections(request)
        latest_trade_event_id = _latest_trade_event_id()
        if latest_trade_event_id:
            current_path = ROOT / "data/state/CURRENT.json"
            current = load_json(current_path) if current_path.exists() else {}
            if current.get("last_trade_event_id") != latest_trade_event_id:
                current["last_trade_event_id"] = latest_trade_event_id
                current["generated_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                atomic_json_write(current_path, current)

        sync_current_account_mirror(ROOT, account)
        review_recorded, review_idempotent = record_post_close_review(account, request)
        unavailable_recorded, unavailable_idempotent = (False, False)
        for trade, event in persisted_trade_events:
            recorded, idempotent = record_unrecoverable_review_prerequisite(account, request, event)
            unavailable_recorded = unavailable_recorded or recorded
            unavailable_idempotent = unavailable_idempotent or idempotent
        # Keep the three human-readable fact documents synchronized before the
        # final Dashboard render.  sync_formal_files owns factual account projection
        # but must not overwrite the lifecycle projection rendered below.
        request_type = str(request.get("request_type") or "").strip().upper()
        account_fact_refresh_only = request_type == "ACCOUNT_FACT_REFRESH"
        account_membership_changed = account_sync_status == "ACCOUNT_FACT_UPDATED" or bool(trade_event_recorded)
        observation_projection_status = "NOT_REQUESTED"
        observation_universe_changed = False
        if (formal_decision_current or account_membership_changed) and not account_fact_refresh_only:
            try:
                observation_universe_changed = persist_monitor_universe(
                    ROOT, account, (request.get("formal_decision") or {}) if formal_decision_current else {}
                )
                observation_projection_status = "UPDATED" if observation_universe_changed else "UNCHANGED"
            except ObservationUniverseResourceLimitError as exc:
                # Account and trade facts are canonical. A resource-protected,
                # non-core observation projection must not roll them back.
                observation_projection_status = "DEFERRED_RESOURCE_LIMIT"
                print(json.dumps({
                    "request_id": request.get("request_id"),
                    "warning": "observation_universe_projection_deferred",
                    "reason": str(exc),
                }, ensure_ascii=False), flush=True)
        elif account_fact_refresh_only:
            # A broker screenshot is an account-fact maintenance input, not an
            # observation-universe mutation. Defer that non-core projection so
            # the canonical account write remains fast and bounded.
            observation_projection_status = "DEFERRED_ACCOUNT_FACT_ONLY"
        # Account screenshots must complete the existing formal projection
        # contract in this same owner: account_fact, Dashboard, archive and
        # experience projections are not silently deferred to an unregistered
        # downstream writer. PR #2789 already removes the duplicate workflow-
        # level Dashboard refresh and the non-core observation-universe rebuild.
        formal_files_sync = sync_formal_files(
            ROOT,
            account,
            defer_dashboard=request_type == "ACCOUNT_FACT_REFRESH",
        )
        # The account workflow renders Dashboard once after strategy equity
        # rebuild; defer only the account-refresh render to avoid duplication.
        dashboard_sync = formal_files_sync


    result = {"ok": True, "request_id": request.get("request_id"), "interaction_scenario": request.get("interaction_scenario"), "account_updated_at": account.get("updated_at"), "dashboard_updated": bool(dashboard_sync.get("dashboard_changed")), "formal_decision_recorded": decision_recorded, "formal_decision_id": decision_id, "trade_event_recorded": trade_event_recorded, "post_close_review_recorded": review_recorded, "post_close_review_idempotent_noop": review_idempotent, "review_prerequisite_unavailable_recorded": unavailable_recorded, "review_prerequisite_unavailable_idempotent_noop": unavailable_idempotent, "formal_files_sync": formal_files_sync, "observation_universe_changed": observation_universe_changed, "observation_projection_status": observation_projection_status, "account_sync_status": account_sync_status, "normalized_non_security_asset_count": normalized_non_security_asset_count, "canonical_ingress_state": canonical_ingress_contract["terminal_state"], "canonical_ingress_failure_reason": None if canonical_ingress_contract["terminal_state"] == CANONICAL_INGRESS_SUBMITTED else canonical_ingress_contract["reason"]}
    if review_recorded and str(request.get("request_type") or "").strip().upper() == "SCHEDULED_REVIEW_COMPLETION":
        # The completion projection owner needs the exact event produced by the
        # same request.  Trade Review events are keyed by market_date, unlike
        # System Review events keyed by occurrence/task_run_id.
        market_date = str(request.get("market_date") or "").strip()
        if not market_date:
            raise ValueError("SCHEDULED_REVIEW_COMPLETION requires market_date")
        if (
            str(request.get("request_type") or "").strip().upper() == "SCHEDULED_REVIEW_COMPLETION"
            and str(request.get("formal_fact_type") or "").strip().upper() in {"FORMAL_POST_CLOSE_REVIEW", "FORMAL_CURRENT_MAIN_DECISION"}
            and str((request.get("presentation_binding") or {}).get("task_id") or "").strip() == "ETF正式决策"
            and str(request.get("occurrence_id") or "").strip()
        ):
            result["canonical_publication"] = f"events/reviews/formal_{request['occurrence_id']}.json"
        else:
            result["canonical_publication"] = f"events/reviews/{market_date}.json"
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

