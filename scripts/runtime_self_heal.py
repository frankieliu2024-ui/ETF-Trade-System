from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from rules_version import parse_master_release_file
except ModuleNotFoundError:
    from scripts.rules_version import parse_master_release_file

try:
    from us_equity_session import US_FRESHNESS_CHECK, US_QUOTE_RECOVERY_SCOPE
except ModuleNotFoundError:
    from scripts.us_equity_session import US_FRESHNESS_CHECK, US_QUOTE_RECOVERY_SCOPE


try:
    from context_read_projection import read_projection_drift
    from historical_case_closure import learning_handoff_drift
except ModuleNotFoundError:
    from scripts.context_read_projection import read_projection_drift
    from scripts.historical_case_closure import learning_handoff_drift

ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / "config" / "runtime_policy.json"
CALENDAR_PATH = ROOT / "config" / "market" / "a_share_trading_calendar_2026.json"
CURRENT_PATH = ROOT / "data" / "state" / "CURRENT.json"
RUNTIME_HEALTH_PATH = ROOT / "data" / "state" / "runtime_health.json"
CONSISTENCY_PATH = ROOT / "data" / "state" / "system_consistency.json"
QUERY_CONTEXT_PATH = ROOT / "data" / "state" / "query_context.json"
DECISION_CONTEXT_PATH = ROOT / "data" / "state" / "decision_context.json"
REVIEW_CONTEXT_PATH = ROOT / "data" / "state" / "review_context.json"
DISCOVERY_PATH = ROOT / "data" / "state" / "formal_discovery_current.json"
E2E_STATUS_PATH = ROOT / "data" / "state" / "e2e_status.json"
MASTER_PATH = ROOT / "ETF规则_MASTER.md"
STATUS_PATH = ROOT / "data" / "state" / "self_healing_status.json"
TZ = ZoneInfo("Asia/Shanghai")

# A global hard FAIL remains globally hard. This narrow list only answers a
# different question: whether the recorded failure is known to be orthogonal to
# a safe, idempotent canonical market refresh. Unknown failures remain blocking.
NON_BLOCKING_MARKET_RECOVERY_CONSISTENCY_ERROR_PREFIXES = (
    "historical_trade_case_mapping:",
)


def load_json(path: Path, default=None):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return default


def atomic_write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def parse_dt(value: object) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        return dt.astimezone(TZ)
    except (TypeError, ValueError):
        return None


def market_open_date(now: datetime, calendar: dict) -> bool:
    day = now.date().isoformat()
    if now.weekday() >= 5:
        return False
    return day not in set(calendar.get("closed_dates") or [])


def in_watch_window(now: datetime) -> bool:
    minute = now.hour * 60 + now.minute
    return (9 * 60 + 15 <= minute <= 11 * 60 + 40) or (13 * 60 <= minute <= 15 * 60 + 15)


def expected_a_share_pulse(now: datetime) -> datetime | None:
    """Return a due decision pulse without requiring an exact watchdog minute.

    The formal decision checkpoints and their immediately preceding producer
    pulses are unchanged. A late workflow-run event or watchdog invocation may
    still evaluate the same legal pulse window; this does not add cadence or
    reinterpret other market nodes.
    """
    minute = now.hour * 60 + now.minute
    checkpoint_pulses = (
        (10 * 60 + 24, 10 * 60 + 19),
        (11 * 60 + 24, 11 * 60 + 19),
        (13 * 60 + 24, 13 * 60 + 19),
        (14 * 60 + 24, 14 * 60 + 19),
    )
    for checkpoint_minute, expected_minute in checkpoint_pulses:
        # Keep the decision-specific check bounded to the interval before the
        # next existing ten-minute producer cadence point. Older gaps remain
        # covered by the existing age/recovery contract below.
        if checkpoint_minute <= minute <= expected_minute + 10:
            return now.replace(
                hour=expected_minute // 60,
                minute=expected_minute % 60,
                second=0,
                microsecond=0,
            )
    return None


def same_day_current_required(now: datetime, current: dict, calendar: dict) -> bool:
    """Require today's canonical A-share CURRENT during an open session."""
    if not market_open_date(now, calendar):
        return False
    minute = now.hour * 60 + now.minute
    return 9 * 60 + 15 <= minute <= 15 * 60 + 15


def same_day_current_missing(now: datetime, current: dict, calendar: dict) -> bool:
    if not same_day_current_required(now, current, calendar):
        return False
    return str(current.get("market_date") or "") != now.date().isoformat()


def current_capture_time(current: dict) -> datetime | None:
    return parse_dt(
        current.get("captured_at")
        or (current.get("data_freshness") or {}).get("captured_at_beijing")
        or (current.get("data_freshness") or {}).get("captured_at")
    )


def master_version() -> str | None:
    release = parse_master_release_file(MASTER_PATH)
    return release.get("version") if release.get("ok") else None


def valid_json(path: Path) -> bool:
    return isinstance(load_json(path), dict)


def derived_learning_handoff_drift(current: dict, *, root: Path | None = None) -> bool:
    """A same-close audit must not leave its formal consumer on the old batch."""
    root=root or ROOT
    if str(current.get("latest_valid_node") or "") not in {"close","1500"}:
        return False
    audit=load_json(root/"data/state/research_contribution_audit.json",{}) or {}
    context=load_json(root/"data/state/decision_context.json",{}) or {}
    mirror=context.get("current") or {}
    if not current.get("latest_snapshot") or audit.get("status")!="READY" or audit.get("close_snapshot")!=current.get("latest_snapshot") or audit.get("market_date")!=current.get("market_date"):
        return False
    if any(str(mirror.get(k) or "")!=str(current.get(k) or "") for k in ("latest_snapshot","market_date","account_snapshot_id","account_snapshot_version","account_fact_updated_at")):
        return False # existing broader recovery owns actual batch drift
    try:
        from research_decision_outcome import learning_source_identity
    except ModuleNotFoundError:
        from scripts.research_decision_outcome import learning_source_identity
    summary=(context.get("research_evidence") or {}).get("research_contribution_audit") or {}
    return summary.get("learning_source_identity")!=learning_source_identity(audit)


def derived_context_identity_drift(current: dict, review_context: dict, *, root: Path | None = None) -> bool:
    """Review is a point-in-time projection, not a continuously refreshed pulse.

    At explicit review nodes require the same underlying snapshot. At ordinary
    live nodes accept an earlier *internally coherent* review; never disguise
    a future snapshot or an inconsistent Discovery/Opportunity pair as valid.
    Align with formal_layers:review_context_aligned in the consistency checker.
    """
    exact_required = str(current.get("latest_valid_node") or "").lower() in {"1130", "close", "1500"}
    if not isinstance(review_context, dict) or not review_context:
        return exact_required
    review_current = review_context.get("current") or {}
    if not isinstance(review_current, dict) or not review_current:
        return exact_required
    keys = ("market_date", "latest_valid_node", "latest_snapshot", "snapshot_commit")
    mismatched = any(
        str(current.get(key) or "") and str(review_current.get(key) or "")
        and str(current[key]) != str(review_current[key])
        for key in keys
    )
    discovery = review_context.get("formal_discovery") or {}
    opportunity = review_context.get("formal_opportunity") or {}
    review_path = str(review_current.get("latest_snapshot") or "")
    review_date = str(review_current.get("market_date") or "")
    node = str(review_current.get("latest_valid_node") or "").lower()
    pair_aligned = bool(
        isinstance(discovery, dict) and isinstance(opportunity, dict)
        and review_context.get("market_date") == review_date
        and discovery.get("latest_snapshot") == review_path
        and discovery.get("market_date") == review_date
        and (opportunity.get("source_discovery_latest_snapshot") or opportunity.get("latest_snapshot")) == review_path
        and opportunity.get("market_date") == review_date
        and str(discovery.get("latest_valid_node") or "").lower() == node
        and str(opportunity.get("latest_valid_node") or "").lower() == node
    )
    if (discovery or opportunity) and not pair_aligned:
        return True
    if exact_required:
        return mismatched or any(current.get(key) and not review_current.get(key) for key in keys)
    current_path = str(current.get("latest_snapshot") or "")
    if not mismatched:
        # Partial legacy pre-review metadata was never a hard live-node gate.
        return False
    # A genuinely earlier same-day or prior-day snapshot is allowed only
    # where the canonical path and its internal projections prove identity.
    import re
    pattern = r"data/market/snapshots/(20\d{2}-\d{2}-\d{2})_\d{6}\.json"
    cm, rm = re.fullmatch(pattern, current_path), re.fullmatch(pattern, review_path)
    if not cm or not rm or not review_path < current_path:
        return True
    if cm.group(1) != str(current.get("market_date") or "") or rm.group(1) != str(review_current.get("market_date") or ""):
        return True
    if not pair_aligned:
        return True
    if root is not None:
        # The earlier review must name a real retained market fact, not a
        # made-up path with an older timestamp.
        snapshot = load_json(root / review_path, {}) or {}
        if not isinstance(snapshot, dict):
            return True
        stored_node = str(snapshot.get("node") or "").lower()
        same_node = stored_node == node or {stored_node, node} <= {"close", "1500"}
        if snapshot.get("market_date") != review_date or not same_node:
            return True
    return False


def discovery_identity_drift(current: dict, discovery: dict) -> bool:
    """Require the canonical Discovery projection to follow CURRENT."""
    if not isinstance(discovery, dict):
        return True
    if str(discovery.get("status") or "").upper() not in {"READY", "PASS", "DEGRADED"}:
        return True
    for key in ("market_date", "latest_snapshot"):
        if str(current.get(key) or "") != str(discovery.get(key) or ""):
            return True
    return str(current.get("latest_valid_node") or "").lower() != str(discovery.get("latest_valid_node") or "").lower()


def latest_unfinished_formal_parent(*, allow_manual: bool = True) -> tuple[str | None, str | None]:
    """Find the newest durable Formal parent that lacks same-request context.

    Reuses the existing market-snapshot producer and formal replay input; it
    never creates a parent, decision source, writer, or parallel recovery state.
    """
    directory = ROOT / "requests" / "live_snapshot"
    parents: list[tuple[datetime, str, Path]] = []
    allowed_sources = {
        "CHATGPT_SCHEDULED_FORMAL_ANALYSIS",
        "CHATGPT_MANUAL_FORMAL_ANALYSIS",
        "CHATGPT_MANUAL_SCHEDULED_FORMAL_ANALYSIS",
    } if allow_manual else {"CHATGPT_SCHEDULED_FORMAL_ANALYSIS"}
    if not directory.exists():
        return None, None
    for path in directory.glob("*.json"):
        request = load_json(path, {}) or {}
        if str(request.get("request_type") or "").upper() != "MARKET_QUOTE_REFRESH":
            continue
        # Scheduled Formal Decision uses the same canonical parent contract as
        # manual Formal Decision. Excluding its actor source makes the
        # self-healer fall back to an older manual parent and can repeatedly
        # steal recovery from the active request.
        if str(request.get("source") or "").upper() not in allowed_sources:
            continue
        request_id = str(request.get("request_id") or "").strip()
        stamp = parse_dt(request.get("requested_at_beijing") or request.get("request_time_beijing"))
        if request_id and stamp:
            parents.append((stamp, request_id, path))
    if not parents:
        return None, None
    _, parent_id, parent_path = max(parents, key=lambda item: item[0])
    query = load_json(QUERY_CONTEXT_PATH, {}) or {}
    pack = query.get("decision_fact_pack") if isinstance(query, dict) else {}
    trigger = pack.get("trigger") if isinstance(pack, dict) else {}
    bound_id = str((trigger or {}).get("request_id") or "").strip() if isinstance(trigger, dict) else ""
    if bound_id == parent_id:
        return None, None
    for candidate in directory.glob("*.json"):
        child = load_json(candidate, {}) or {}
        if str(child.get("request_type") or "").upper() == "BUSINESS_DECISION_SOURCE" and str(child.get("parent_request_id") or "").strip() == parent_id:
            return None, None
    return str(parent_path.relative_to(ROOT)).replace("\\", "/"), parent_id

def formal_parent_handoff_gap(*, allow_manual: bool = True) -> tuple[str | None, str | None, str | None]:
    """Detect a READY Formal parent whose completion projection is still absent.

    This is an observability/escalation guard only. It never replays a Formal
    Decision and never creates BDS, completion, event, report, or notification.
    A parent is considered eligible only when the existing request-bound gate
    explicitly says READY/reply_freezable for that same request.
    """
    directory = ROOT / "requests" / "live_snapshot"
    parents: list[tuple[datetime, str, Path]] = []
    allowed_sources = {
        "CHATGPT_SCHEDULED_FORMAL_ANALYSIS",
        "CHATGPT_MANUAL_FORMAL_ANALYSIS",
        "CHATGPT_MANUAL_SCHEDULED_FORMAL_ANALYSIS",
    } if allow_manual else {"CHATGPT_SCHEDULED_FORMAL_ANALYSIS"}
    for path in directory.glob("*.json") if directory.exists() else []:
        request = load_json(path, {}) or {}
        if str(request.get("request_type") or "").upper() != "MARKET_QUOTE_REFRESH":
            continue
        if str(request.get("source") or "").upper() not in allowed_sources:
            continue
        request_id = str(request.get("request_id") or "").strip()
        stamp = parse_dt(request.get("requested_at_beijing") or request.get("request_time_beijing"))
        if request_id and stamp:
            parents.append((stamp, request_id, path))
    if not parents:
        return None, None, None
    _, parent_id, parent_path = max(parents, key=lambda item: item[0])
    e2e = load_json(E2E_STATUS_PATH, {}) or {}
    gate = ((e2e.get("components") or {}).get("decision_context") or {}).get("formal_reply_gate") or {}
    if str(gate.get("request_id") or "").strip() != parent_id or not bool(gate.get("reply_freezable")):
        return None, None, None
    bds = False
    completion = False
    for path in directory.glob("*.json"):
        item = load_json(path, {}) or {}
        if str(item.get("parent_request_id") or "").strip() != parent_id:
            continue
        request_type = str(item.get("request_type") or "").upper()
        source = str(item.get("source") or "").upper()
        fact_type = str(item.get("formal_fact_type") or "").upper()
        report_type = str(item.get("report_type") or ((item.get("presentation_binding") or {}).get("report_type") or "")).upper()
        bds = bds or request_type == "BUSINESS_DECISION_SOURCE"
        completion = completion or (
            request_type == "SCHEDULED_REVIEW_COMPLETION"
            and source == "CHATGPT_DIRECT_GITHUB_CONTENTS_WRITER"
            and fact_type == "FORMAL_CURRENT_MAIN_DECISION"
            and report_type == "ETF_FORMAL_DECISION"
        )
    event_found = False
    review_dir = ROOT / "events" / "reviews"
    for path in review_dir.glob("*.json") if review_dir.exists() else []:
        item = load_json(path, {}) or {}
        event_type = str(item.get("event_type") or item.get("formal_fact_type") or "").upper()
        report_type = str(item.get("report_type") or ((item.get("presentation_binding") or {}).get("report_type") or "")).upper()
        if (
            (str(item.get("parent_request_id") or "").strip() == parent_id or str(item.get("request_id") or "").strip() == parent_id)
            and event_type in {"FORMAL_POST_CLOSE_REVIEW", "FORMAL_CURRENT_MAIN_DECISION"}
            and report_type == "ETF_FORMAL_DECISION"
        ):
            event_found = True
            break
    if bds and completion and event_found:
        return None, None, None
    missing = ",".join(name for name, present in (("BDS", bds), ("COMPLETION", completion), ("FORMAL_EVENT", event_found)) if not present)
    return str(parent_path.relative_to(ROOT)).replace("\\\\", "/"), parent_id, missing


def previous_status() -> dict:
    data = load_json(STATUS_PATH, {})
    return data if isinstance(data, dict) else {}


VOLATILE_HEALTH_OBSERVATION_FIELDS = frozenset({
    "checked_at",
    "current_capture_age_seconds",
})


def semantic_status_changed(previous: dict, current: dict) -> bool:
    """Return whether a self-healing status change has business meaning.

    Healthy/no-action assessments may refresh observation metadata without
    creating a main mutation. All failure, recovery, trigger, identity, and
    capture-time changes remain persistence-significant and fail closed.
    """
    if not previous:
        return True
    healthy_no_action = {
        str(previous.get("classification") or "").upper(),
        str(current.get("classification") or "").upper(),
    } == {"HEALTHY"} and {
        str(previous.get("recommended_action") or "").upper(),
        str(current.get("recommended_action") or "").upper(),
    } == {"NONE"}
    if not healthy_no_action:
        return previous != current
    previous_semantic = {
        key: value
        for key, value in previous.items()
        if key not in VOLATILE_HEALTH_OBSERVATION_FIELDS
    }
    current_semantic = {
        key: value
        for key, value in current.items()
        if key not in VOLATILE_HEALTH_OBSERVATION_FIELDS
    }
    return previous_semantic != current_semantic


def recent_attempts(previous: dict, now: datetime) -> list[str]:
    result: list[str] = []
    cutoff = now - timedelta(hours=1)
    for raw in previous.get("snapshot_refresh_attempts") or []:
        dt = parse_dt(raw)
        if dt and dt >= cutoff:
            result.append(dt.isoformat(timespec="seconds"))
    return result


def _repairable_derived_membership_mismatch() -> bool:
    """Allow canonical recovery to rebuild a stale derived membership projection.

    This is narrow: every unexpected detected member must be an explicitly
    classified OTHER account asset, and no expected stock member may be missing.
    Unknown or genuine stock mismatches remain blocking.
    """
    try:
        from scripts.build_stock_context import active_account_asset_codes
    except ModuleNotFoundError:
        from build_stock_context import active_account_asset_codes
    account = load_json(ROOT / "data" / "state" / "account_fact.json", {}) or {}
    stock_context = load_json(ROOT / "data" / "state" / "stock_context.json", {}) or {}
    membership = active_account_asset_codes(ROOT, account)
    detected = {
        str(item.get("code") or "").strip()
        for item in ((stock_context.get("default_stock_layer") or {}).get("detected_non_etf_stocks") or [])
        if isinstance(item, dict) and str(item.get("code") or "").strip()
    }
    expected = set(membership.get("stocks") or set())
    other = set(membership.get("other") or set())
    return bool(detected - expected) and not (expected - detected) and (detected - expected) <= other


def consistency_market_recovery_gate(consistency: dict) -> dict:
    """Classify whether a global consistency FAIL blocks safe market recovery.

    The global FAIL is never downgraded. This gate only permits the existing
    canonical market-refresh path to proceed when every recorded hard error is
    explicitly known to be outside market production/recovery semantics.
    Missing/unknown error attribution remains fail-safe and blocking.
    """
    status = str(consistency.get("status") or "UNKNOWN").upper()
    errors = [str(item).strip() for item in (consistency.get("errors") or []) if str(item).strip()]
    if status != "FAIL":
        return {
            "global_status": status,
            "blocks_market_recovery": False,
            "classification": "NO_GLOBAL_HARD_FAIL",
            "errors": errors,
        }
    # Only a hard error emitted and attributed by the US quote check is
    # orthogonal to A-share recovery. A legacy prefix, unknown scope, or any
    # mixed unclassified hard error cannot authorize recovery.
    scoped_quote_errors = {
        f"{US_FRESHNESS_CHECK}: {item['detail']}"
        for item in consistency.get("checks", [])
        if isinstance(item, dict) and item.get("name") == US_FRESHNESS_CHECK
        and item.get("status") == "FAIL" and item.get("failure_scope") == US_QUOTE_RECOVERY_SCOPE
        and isinstance(item.get("detail"), str)
    }
    declared_count = consistency.get("hard_error_count")
    complete_attribution = declared_count is None or declared_count == len(errors)
    if errors and complete_attribution and all(
        error in scoped_quote_errors
        or any(error.startswith(prefix) for prefix in NON_BLOCKING_MARKET_RECOVERY_CONSISTENCY_ERROR_PREFIXES)
        for error in errors
    ):
        return {
            "global_status": status,
            "blocks_market_recovery": False,
            "classification": "GLOBAL_FAIL_KNOWN_NONBLOCKING_FOR_MARKET_RECOVERY",
            "errors": errors,
        }
    if (
        errors
        and all(error.startswith("stock_runtime:dynamic_account_membership:") for error in errors)
        and _repairable_derived_membership_mismatch()
    ):
        return {
            "global_status": status,
            "blocks_market_recovery": False,
            "classification": "GLOBAL_FAIL_REPAIRABLE_DERIVED_MEMBERSHIP",
            "errors": errors,
            "recovery_note": "canonical market recovery may rebuild stale stock_context; consistency remains FAIL until rechecked",
        }
    return {
        "global_status": status,
        "blocks_market_recovery": True,
        "classification": "GLOBAL_FAIL_BLOCKS_MARKET_RECOVERY_FAIL_SAFE",
        "errors": errors,
    }


def load_consistency_report(path: Path | None = None) -> dict:
    """Read the same report being assessed by the caller, when supplied."""
    return load_json(path or CONSISTENCY_PATH, {}) or {}


def assess(now: datetime | None = None, *, consistency_report_path: Path | None = None) -> dict:
    now = (now or datetime.now(TZ)).astimezone(TZ)
    policy = load_json(POLICY_PATH, {}) or {}
    self_healing = policy.get("self_healing") or {}
    calendar = load_json(CALENDAR_PATH, {}) or {}
    current = load_json(CURRENT_PATH, {}) or {}
    health = load_json(RUNTIME_HEALTH_PATH, {}) or {}
    consistency = load_consistency_report(consistency_report_path)
    consistency_gate = consistency_market_recovery_gate(consistency)
    previous = previous_status()
    attempts = recent_attempts(previous, now)

    enabled = bool(self_healing.get("enabled", False))
    trigger_age = int(self_healing.get("watchdog_trigger_age_seconds", 780))
    min_retrigger = int(self_healing.get("minimum_retrigger_seconds", 480))
    max_attempts = int(self_healing.get("max_snapshot_repair_attempts_per_hour", 2))
    open_day = market_open_date(now, calendar)
    watch_window = open_day and in_watch_window(now)
    same_day_required = same_day_current_required(now, current, calendar)
    same_day_missing = same_day_current_missing(now, current, calendar)
    captured = current_capture_time(current)
    age_seconds = int((now - captured).total_seconds()) if captured else None
    expected_pulse = expected_a_share_pulse(now) if open_day else None
    expected_pulse_missing = bool(
        expected_pulse and (captured is None or captured < expected_pulse)
    )
    health_status = str(health.get("status") or health.get("quality_status") or "UNKNOWN").upper()
    consistency_status = str(consistency.get("status") or "UNKNOWN").upper()
    master_ver = master_version()
    current_ver = str(current.get("rules_version") or "")
    review_context = load_json(REVIEW_CONTEXT_PATH, {}) or {}
    discovery = load_json(DISCOVERY_PATH, {}) or {}
    # Automatic watchdog recovery must never let an unfinished manual request
    # occupy the global formal gate for a later scheduled occurrence. Manual
    # requests remain recoverable only through their explicit manual path.
    # Formal Decision no longer consumes historical market-refresh parents.
    # Keep legacy archival inspection separate from active watchdog assessment.
    formal_replay_path, formal_replay_parent_id = None, None
    formal_handoff_path, formal_handoff_parent_id, formal_handoff_missing = formal_parent_handoff_gap(allow_manual=True)
    review_ver = str(review_context.get("rules_version") or "")
    review_identity_drift = (
        str(current.get("market_date") or "") == now.date().isoformat()
        and derived_context_identity_drift(current, review_context, root=ROOT)
    )
    discovery_drift = discovery_identity_drift(current, discovery)

    classification = "HEALTHY"
    action = "NONE"
    reason = "runtime state is within self-healing bounds"

    if master_ver is None:
        classification, action, reason = "RULES_VERSION_METADATA_INVALID", "ESCALATE", "MASTER current release metadata cannot be parsed safely"
    elif not current_ver or master_ver != current_ver:
        classification, action, reason = "RULES_VERSION_METADATA_DRIFT", "SYNC_RULES_VERSION_METADATA", f"MASTER={master_ver}, CURRENT={current_ver}"
    elif discovery_drift:
        classification, action, reason = "DISCOVERY_IDENTITY_DRIFT", "REFRESH_SNAPSHOT", "canonical Discovery does not match CURRENT market snapshot"
    elif review_ver and review_ver != master_ver:
        classification, action, reason = "DERIVED_CONTEXT_RULES_VERSION_DRIFT", "REBUILD_DERIVED_CONTEXTS", f"MASTER={master_ver}, REVIEW_CONTEXT={review_ver}"
    elif review_identity_drift:
        classification, action, reason = "DERIVED_CONTEXT_IDENTITY_DRIFT", "REBUILD_DERIVED_CONTEXTS", "review_context identity does not match canonical CURRENT market snapshot"
    elif enabled and learning_handoff_drift(ROOT,current):
        classification, action, reason = "DERIVED_HISTORICAL_CASE_LEARNING_DRIFT", "REBUILD_DERIVED_CONTEXTS", "verified historical CASE attribution changed; same-close learning and execution attribution must be rebuilt"
    elif enabled and derived_learning_handoff_drift(current,root=ROOT):
        classification, action, reason = "DERIVED_RESEARCH_HANDOFF_DRIFT", "REBUILD_DERIVED_CONTEXTS", "same-close learning published but formal summary is stale"
    elif enabled and read_projection_drift(ROOT,current):
        classification, action, reason = "DERIVED_READ_PROJECTION_DRIFT", "REBUILD_DERIVED_CONTEXTS", "same-node market read mirrors or duplicate context evidence need bounded publication"
    elif not enabled:
        classification, action, reason = "DISABLED", "NONE", "self-healing disabled by runtime policy"
    elif consistency_gate["blocks_market_recovery"]:
        classification, action, reason = "CONSISTENCY_REGRESSION", "ESCALATE", "system consistency has a hard failure that is not proven orthogonal to canonical market recovery"
    elif same_day_missing:
        last_trigger = parse_dt(previous.get("last_snapshot_refresh_trigger_at"))
        seconds_since_trigger = int((now - last_trigger).total_seconds()) if last_trigger else None
        if len(attempts) >= max_attempts:
            classification, action, reason = "PERSISTENT_RUNTIME_FAILURE", "ESCALATE", "same-day CURRENT is missing and snapshot repair is already at the hourly attempt limit"
        elif seconds_since_trigger is not None and seconds_since_trigger < min_retrigger:
            classification, action, reason = "REPAIR_COOLDOWN", "NONE", f"same-day CURRENT is missing but snapshot refresh is in cooldown ({seconds_since_trigger}s < {min_retrigger}s)"
        else:
            classification, action, reason = "SAME_DAY_CURRENT_MISSING", "REFRESH_SNAPSHOT", f"market_date={current.get('market_date')!r}, expected={now.date().isoformat()}"
    elif expected_pulse_missing:
        last_trigger = parse_dt(previous.get("last_snapshot_refresh_trigger_at"))
        seconds_since_trigger = int((now - last_trigger).total_seconds()) if last_trigger else None
        if len(attempts) >= max_attempts:
            classification, action, reason = "PERSISTENT_RUNTIME_FAILURE", "ESCALATE", "expected A-share pulse is missing and snapshot repair is already at the hourly attempt limit"
        elif seconds_since_trigger is not None and seconds_since_trigger < min_retrigger:
            classification, action, reason = "REPAIR_COOLDOWN", "NONE", f"expected A-share pulse is missing but snapshot refresh is in cooldown ({seconds_since_trigger}s < {min_retrigger}s)"
        else:
            classification, action, reason = "EXPECTED_PULSE_MISSING", "REFRESH_SNAPSHOT", f"expected pulse={expected_pulse.isoformat(timespec='seconds')}, capture={captured.isoformat(timespec='seconds') if captured else None}"
    elif watch_window and (captured is None or age_seconds is None or age_seconds > trigger_age or health_status == "FAILED"):
        last_trigger = parse_dt(previous.get("last_snapshot_refresh_trigger_at"))
        seconds_since_trigger = int((now - last_trigger).total_seconds()) if last_trigger else None
        if len(attempts) >= max_attempts:
            classification, action, reason = "PERSISTENT_RUNTIME_FAILURE", "ESCALATE", f"snapshot refresh already attempted {len(attempts)} time(s) in the last hour"
        elif seconds_since_trigger is not None and seconds_since_trigger < min_retrigger:
            classification, action, reason = "REPAIR_COOLDOWN", "NONE", f"snapshot refresh is in cooldown ({seconds_since_trigger}s < {min_retrigger}s)"
        else:
            classification, action, reason = "SCHEDULE_MISSED_OR_STALE", "REFRESH_SNAPSHOT", f"capture age={age_seconds!r}s, health={health_status}, threshold={trigger_age}s"
    elif formal_handoff_path:
        # Formal Decision completion is owned by the decision actor/canonical
        # completion owner. This is an observation-only projection gap and
        # must never suppress a due A-share pulse or stale-snapshot recovery.
        classification, action, reason = "FORMAL_PARENT_HANDOFF_PENDING", "NONE", f"Formal Decision parent {formal_handoff_parent_id} lacks post-reply projection: {formal_handoff_missing}; observation only, no replay and no market-refresh gate"
    elif consistency_status == "FAIL":
        classification, action, reason = "CONSISTENCY_REGRESSION", "ESCALATE", "global consistency hard failure remains active; no market refresh is currently required"
    elif not valid_json(QUERY_CONTEXT_PATH) or not valid_json(DECISION_CONTEXT_PATH):
        classification, action, reason = "DERIVED_CONTEXT_INVALID", "REBUILD_DERIVED_CONTEXTS", "query_context or decision_context is missing/invalid JSON"
    return {
        "schema_version": "1.1",
        "checked_at": now.isoformat(timespec="seconds"),
        "mode": "DETERMINISTIC_RUNTIME_SELF_HEALING",
        "enabled": enabled,
        "classification": classification,
        "recommended_action": action,
        "reason": reason,
        "market_open_date": open_day,
        "watch_window_active": watch_window,
        "same_day_current_required": same_day_required,
        "same_day_current_missing": same_day_missing,
        "current_capture_at": captured.isoformat(timespec="seconds") if captured else None,
        "current_capture_age_seconds": age_seconds,
        "expected_pulse_at": expected_pulse.isoformat(timespec="seconds") if expected_pulse else None,
        "expected_pulse_missing": expected_pulse_missing,
        "runtime_health_status": health_status,
        "system_consistency_status": consistency_status,
        "market_recovery_consistency_gate": consistency_gate,
        "master_rules_version": master_ver,
        "current_rules_version": current_ver or None,
        "review_context_rules_version": review_ver or None,
        "review_context_identity_drift": review_identity_drift,
        "discovery_identity_drift": discovery_drift,
        "formal_replay_request": formal_replay_path,
        "formal_replay_parent_id": formal_replay_parent_id,
        "formal_handoff_parent_id": formal_handoff_parent_id,
        "formal_handoff_missing": formal_handoff_missing,
        "snapshot_refresh_attempts": attempts,
        "last_snapshot_refresh_trigger_at": previous.get("last_snapshot_refresh_trigger_at"),
        "last_safe_repair_at": previous.get("last_safe_repair_at"),
        "safety_boundary": {
            "may_modify_master": False,
            "may_change_trading_permission": False,
            "may_change_provider_policy": False,
            "may_auto_trade": False,
            "may_ai_patch_main": False,
        },
    }


def repair_safe(status: dict, now: datetime | None = None) -> dict:
    now = (now or datetime.now(TZ)).astimezone(TZ)
    action = status.get("recommended_action")
    repaired: list[str] = []
    if action == "SYNC_RULES_VERSION_METADATA":
        current = load_json(CURRENT_PATH, {}) or {}
        version = master_version()
        if version and current.get("rules_version") != version:
            current["rules_version"] = version
            atomic_write_json(CURRENT_PATH, current)
            repaired.append("CURRENT.rules_version")
    status["safe_repairs_applied"] = repaired
    if repaired:
        status["derived_contexts_rebuild_required"] = True
        status["derived_contexts_rebuild_reason"] = "CURRENT.rules_version changed; rebuild through the existing state/query context producers"
    status["last_safe_repair_at"] = now.isoformat(timespec="seconds") if repaired else status.get("last_safe_repair_at")
    return status


def record_trigger(status: dict, now: datetime | None = None) -> dict:
    now = (now or datetime.now(TZ)).astimezone(TZ)
    attempts = recent_attempts(status, now)
    attempts.append(now.isoformat(timespec="seconds"))
    status["snapshot_refresh_attempts"] = attempts
    status["last_snapshot_refresh_trigger_at"] = now.isoformat(timespec="seconds")
    status["trigger_recorded"] = True
    return status


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--assess", action="store_true")
    parser.add_argument("--repair-safe", action="store_true")
    parser.add_argument("--record-trigger", action="store_true")
    args = parser.parse_args()

    previous = previous_status()
    status = assess()
    if args.repair_safe:
        status = repair_safe(status)
    if args.record_trigger:
        status = record_trigger(status)
    explicit_mutation = args.repair_safe or args.record_trigger
    if explicit_mutation or semantic_status_changed(previous, status):
        atomic_write_json(STATUS_PATH, status)
    print(json.dumps(status, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
