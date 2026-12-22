Warning: truncated output (original token count: 81224)
Total output lines: 5747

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
from sync_formal_files import sync_formal_files, sync_dashboard_projection, latest_canonical_formal_decision, format_position_pnl, overlay_latest_market_prices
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
    from trade_cross_chain_contract import validate_trade_cross_chain
except ModuleNotFoundError:
    from scripts.trade_cross_chain_contract import validate_trade_cross_chain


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
            "account_snapshot_version",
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



def fixed_ratio_metrics(position: dict, record: dict | None = None) -> tuple[str, str, str, str]:
    quantity = int(position.get("quantity") or 0)
    if quantity <= 0:
        return ("—", "—", "—", "无当前持仓")
    cost = float(position.get("cost") or position.get("cost_price") or 0)
    current = position_metric(position, "current_price", "last_price")
    if cost <= 0:
        return ("无法确认", "无法确认", "无法确认", "成本缺失")
    current_pct = (current - cost) / cost * 100
    stored_high = record.get("high_water_return_pct") if isinstance(record, dict) else None
    try:
        highest_pct = max(float(stored_high), 0.0)
    except (TypeError, ValueError):
        highest_pct = max(0.0, current_pct)
    highest_pct = max(highest_pct, current_pct if record is None else highest_pct)
    drawdown = highest_pct - current_pct
    return (
        f"{current_pct:+.2f}%",
        f"{highest_pct:+.2f}%",
        f"{drawdown:.2f}%",
        (str(record.get("coverage_as_of") or "").replace("T", " ").split("+", 1)[0][:16]
         if isinstance(record, dict) and record.get("coverage_as_of") else "未覆盖"),
    )

def build_dashboard_block(account: dict, decision: dict | None, request: dict) -> str:
    positions = overlay_latest_market_prices(ROOT, account.get("positions") or [])
    fixed_ratio_records = refresh_fixed_ratio_metrics(root, account)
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
    lines = ["## 云端实时状态（自动同步）", "", f"> 更新时间：{account.get('updated_at','')}  ", f"> 来源：{account.get('source','')}  ", f"> 场景：{scenario}  ", "> 本区块只同步已确认账户事实与ChatGPT已形成的正式决策；自动程序不得自行推导交易权限或下单。", "", "|项目|最新事实|", "|-|-|", f"|总资产|{money(account.get('total_asset'))}|", f"|股票市值|{money(account.get('stock_market_value'))}|", f"|可用资金|{money(account.get('cash'))}|", f"|账户持仓盈亏|{money(account.get('holding_pnl'))}|", f"|当日盈亏|{money(account.get('daily_pnl'))}（{float(account.get('daily_pnl_pct') or 0):+.2f}%）|", f"|账户总风险暴露率|约{exposure:.2f}%|", f"|ETF持仓浮动盈亏|{money(etf_pnl)}|", *(([f"|ETF策略Gross权益|{money(formal_risk_equity)}|"] if formal_risk_equity is not None else [])), f"|ETF策略当前正式风险率|约{risk_rate:.2f}%（Gross canonical；Known-net仅作历史兼容）|", "", "### 当前持仓事实", "", "|标的|数量|成本|现价|市值|浮动盈亏|当前收益率|最高收益率|回落幅度|行情快照时间|", "|-|-:|-:|-:|-:|-:|-:|-:|-:|-:|"]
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
        for index, review in enumerate(re…31224 tokens truncated…xecutable(trade: dict) -> bool:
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
        return explicit

    screenshot_confirmed_at = (
        request.get("screenshot_captured_at_beijing")
        or request.get("account_updated_at")
        or account_fact.get("account_screenshot_captured_at_beijing")
        or account_fact.get("updated_at")
        or request.get("requested_at_beijing")
    )
    source = account_fact.get("source") or request.get("source") or "BROKER_SCREENSHOT"

    def same_trade(left: dict, right: dict) -> bool:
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
        if not any(same_trade(trade, existing) for existing in normalized):
            normalized.append(trade)
    return normalized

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
    if not isinstance(positions, list) and request_type != "TRADE_FACT_REFRESH":
        return supplied, 0
    normalized = json.loads(json.dumps(supplied))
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
    if market_date:
        normalized["market_date"] = market_date
        normalized["last_confirmed_market_date"] = market_date
    if market_boundary:
        normalized["broker_displayed_at_beijing"] = market_boundary
        normalized["screenshot_display_time"] = market_boundary
    if receipt_time:
        normalized["account_screenshot_captured_at_beijing"] = str(receipt_time)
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
    normalized["_screenshot_clear_missing_fields"] = [
        field for field in summary_fields
        if field not in supplied and not (
            field == "total_asset" and "total_assets" in supplied
            or field == "stock_market_value" and "securities_market_value" in supplied
            or field == "cash" and "available_cash" in supplied
            or field == "holding_pnl" and "floating_pnl" in supplied
        )
    ]
    normalized.setdefault("source", request.get("source") or "CHATGPT_USER_BROKER_SCREENSHOT")
    if _is_complete_account_snapshot(normalized):
        snapshot_id = str(normalized.get("account_snapshot_id") or "").strip() or _account_snapshot_identity(request, normalized)
        normalized["account_snapshot_id"] = snapshot_id
        normalized["account_snapshot_version"] = snapshot_id
        normalized["account_snapshot_source_request_id"] = str(request.get("request_id") or "")
        normalized["account_snapshot_observed_at"] = str(normalized.get("broker_displayed_at_beijing") or normalized.get("account_screenshot_captured_at_beijing") or normalized.get("updated_at") or "")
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


def _is_complete_account_snapshot(supplied: dict) -> bool:
    source = str(supplied.get("source") or "").upper()
    required = ("total_asset", "cash", "stock_market_value")
    has_core_summary = all(_snapshot_number(supplied.get(field)) is not None for field in required)
    return ("BROKER" in source or "SCREENSHOT" in source) and has_core_summary and isinstance(supplied.get("positions"), list)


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
    canonical = {}
    order = []
    source_rows = supplied_rows if snapshot_mode else rows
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
    if not snapshot_mode:
        for code, row in supplied_by_code.items():
            if code in canonical:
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
    if not clear_missing and ("BROKER" in source or "SCREENSHOT" in source):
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
        if key not in {"settlement_obligations", "_screenshot_clear_missing_fields"} and value is not None:
            merged[key] = json.loads(json.dumps(value))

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
        supplied.get("last_confirmed_market_date")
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
    merged["settlement_obligations"] = _merge_settlement_obligations(prior or {}, supplied or {})
    for key in ("formal_action", "orders", "trades", "fee_facts", "account_reconciliation",
                "account_change_events_after_confirmed_at", "lifecycle", "confirmed_trades",
                "formal_decision", "reconciliation_metadata"):
        if key not in merged and key in (prior or {}):
            merged[key] = json.loads(json.dumps(prior[key]))
    _canonicalize_settlement_account(merged)
    _reconcile_known_ipo_events(merged)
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
    old_time = parse_time(prior.get("updated_at"))
    new_time = parse_time(supplied.get("updated_at"))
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
        if event_id and event_id in prior_ids and event_id in derived_ids:
            continue
        code = str(trade.get("code") or "").strip()
        side = str(trade.get("side") or "").upper().strip()
        quantity = float(trade.get("quantity") or 0)
        price = float(trade.get("price") or 0)
        amount = float(trade.get("amount") or quantity * price)
        if not code or quantity <= 0 or price < 0 or side not in {"BUY", "SELL"}:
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
            new_qty = max(0.0, old_qty - quantity)
            row["quantity"] = int(new_qty) if new_qty.is_integer() else new_qty
            available = float(row.get("available_quantity") or 0)
            row["available_quantity"] = int(max(0.0, available - quantity)) if max(0.0, available - quantity).is_integer() else max(0.0, available - quantity)
        applied.append(event_id or f"{code}:{side}:{quantity}:{price}")
    if applied:
        cash = result.get("cash")
        if isinstance(cash, (int, float)):
            derived_cash = round(float(cash) + net_cash_delta, 2)
            result["cash"] = derived_cash
            if fee_pending:
                result["cash_derived_before_unconfirmed_fees"] = derived_cash
                result["cash_fact_status"] = "DERIVED_GROSS_PENDING_FEES"
                result["cash_fact_source"] = "confirmed_trades_plus_prior_cash_before_fees"
                result["cash_precision"] = "GROSS_BEFORE_UNCONFIRMED_FEES"
            else:
                result["available_cash"] = derived_cash
                result["deployable_cash_before_settlement"] = derived_cash
                result["cash_fact_status"] = "DERIVED_FROM_CONFIRMED_TRADE"
                result["cash_fact_source"] = "confirmed_trades_plus_prior_cash"
                result["cash_precision"] = "NET_AFTER_CONFIRMED_FEES"
        result["trade_derived_state"] = {"status": "APPLIED", "applied_trade_ids": applied, "fields": ["positions.quantity", "positions.available_quantity", "positions.cost", "cash"], "market_fields_unchanged": True, "fee_status": "PENDING_CONFIRMATION" if fee_pending else "CONFIRMED", "cash_precision": "GROSS_BEFORE_UNCONFIRMED_FEES" if fee_pending else "NET_AFTER_CONFIRMED_FEES"}
    return result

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
    trades = _request_trade_events(request)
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
            supplied_account = merge_account_fact(prior_account, supplied_account)
            if str(request.get("request_type") or "").strip().upper() == "TRADE_FACT_REFRESH":
                supplied_account = apply_trade_derived_account_state(prior_account, supplied_account, trades)
            # TRADE_FACT_REFRESH carries a confirmed-trade envelope, not an
            # account snapshot status.  After deterministic derivation the
            # resulting account fact is the canonical valid projection; do not
            # let the transport marker CONFIRMED block persistence.
            if str(request.get("request_type") or "").strip().upper() == "TRADE_FACT_REFRESH":
                supplied_account["status"] = "VALID"
            else:
                supplied_account.setdefault("status", "VALID")
            supplied_account.setdefault("validity_mode", "EVENT_DRIVEN_CARRY_FORWARD")
            if account_fact_is_older(prior_account, supplied_account):
                account_sync_status = "STALE_ACCOUNT_FACT_IGNORED"
            else:
                # Use the canonicalized event history returned by merge_account_fact:
                # it may have upgraded a previously unresolved IPO registration.
                prior_events = supplied_account.get("account_change_events_after_confirmed_at") or []
                new_events = _account_change_events(prior_account, supplied_account, request, trades)
                known = {str(x.get("idempotency_key") or x.get("event_id") or "") for x in prior_events}
                supplied_account["account_change_events_after_confirmed_at"] = prior_events + [x for x in new_events if str(x.get("idempotency_key")) not in known]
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
            if existing:
                event, event_id, trade_event_recorded = existing, str(existing.get("event_id") or ""), True
                # A request-scoped replay may repair an earlier unlinked trade, but
                # never by guessing from the latest account action.  The replay must
                # carry an explicit decision identity or a same-request formal decision.
                explicit_replay_decision_id = str(trade.get("linked_decision_id") or trade.get("decision_id") or decision_id or "").strip()
                if not str(event.get("linked_decision_id") or "").strip() and explicit_replay_decision_id:
                    event["linked_decision_id"] = explicit_replay_decision_id
                # A request-scoped confirmation time is authoritative for an
                # idempotent replay.  Never replace an earlier PIT confirmation with
                # the current account snapshot's updated_at.
                changed = False
                requested_confirmed_at = str(trade.get("confirmed_at_beijing") or request.get("requested_at_beijing") or trade.get("executed_at") or "").strip()
                if requested_confirmed_at and str(event.get("confirmed_at_beijing") or "") != requested_confirmed_at:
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
                event = {"event_id": event_id, "idempotency_key": idempotency_key, "confirmed_at_beijing": confirmed_at, "executed_at_beijing": trade.get("executed_at_beijing") or trade.get("executed_at") or trade.get("trade_time_beijing") or trade.get("trade_time") or confirmed_at, "account_confirmed_at_beijing": trade.get("account_confirmed_at_beijing"), "execution_date": trade.get("execution_date") or str(confirmed_at)[:10], "confirmation_date": trade.get("confirmation_date") or str(confirmed_at)[:10], "notification_id": trade.get("notification_id"), "name": trade.get("name"), "code": trade.get("code"), "side": trade.get("side"), "quantity": trade.get("quantity"), "price": trade.get("price"), "amount": trade.get("amount"), "lifecycle": trade.get("lifecycle"), "source": trade.get("source", account.get("source")), "source_confidence": trade.get("source_confidence"), "linked_decision_id": linked_decision_id or None, "hypothesis_id": trade.get("hypothesis_id") or attribution.get("hypothesis_id") or None, "execution_status": "EXECUTED", "execution_attribution": attribution}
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
            archive_line = f"- {event['confirmed_at_beijing']}：{event.get('name')}（{event.get('code')}）{event.get('side')} {int(event.get('quantity') or 0):,}份/股，成交价{event.get('price')}，成交本金{float(event.get('amount') or 0):,.2f}元；来源：{event.get('source')}。"
            case_line = f"- 待复盘CASE｜{event['confirmed_at_beijing']}｜{event.get('name')}（{event.get('code')}）｜{event.get('side')} {int(event.get('quantity') or 0):,}份/股｜生命周期：{event.get('lifecycle') or '待确认'}｜仅登记真实成交，复盘结论留待盘后形成。"
            upsert_formal_line(ROOT, ARCHIVE.name, TRADE_START, TRADE_END, event_id, archive_line, before_heading="## 6. 历史Excel与专项数据来源")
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

