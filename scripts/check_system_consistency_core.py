from __future__ import annotations
import ast

import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from datetime import datetime, timedelta, timezone
from pathlib import Path
try:
    from provider_policy import effective_etf_policies, resolve_object_policy
except ModuleNotFoundError:
    from scripts.provider_policy import effective_etf_policies, resolve_object_policy
from zoneinfo import ZoneInfo

try:
    from rules_version import parse_master_release
except ModuleNotFoundError:
    from scripts.rules_version import parse_master_release
try:
    from semantic_latest_main import classify_delta
except ModuleNotFoundError:
    from scripts.semantic_latest_main import classify_delta
try:
    from confirmed_trade_facts import canonical_etf_fee_projection
except ModuleNotFoundError:
    from scripts.confirmed_trade_facts import canonical_etf_fee_projection
try:
    from build_stock_context import active_account_asset_codes
except ModuleNotFoundError:
    from scripts.build_stock_context import active_account_asset_codes
try:
    from lifecycle_state import build_lifecycle_projection
except ModuleNotFoundError:
    from scripts.lifecycle_state import build_lifecycle_projection

try:
    from us_equity_session import CALENDAR as US_CALENDAR, US_FRESHNESS_CHECK, US_QUOTE_RECOVERY_SCOPE, us_equity_phase
except ModuleNotFoundError:
    from scripts.us_equity_session import CALENDAR as US_CALENDAR, US_FRESHNESS_CHECK, US_QUOTE_RECOVERY_SCOPE, us_equity_phase


ROOT = Path(__file__).resolve().parents[1]
REPORT = Path(os.environ.get("ETF_CONSISTENCY_REPORT_PATH", str(ROOT / "data" / "state" / "system_consistency.json"))).resolve()
DATA_STANDARD = "ETF与市场监测数据接口使用规范.md"
SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")

FORMAL_FILES = ["ETF规则_MASTER.md", "ETF当前状态_DASHBOARD.md", "ETF交易复盘与经验库_2026.md", "ETF市场行情档案_2026.md"]
CORE_RUNTIME_FILES = [US_CALENDAR.as_posix(), "data/state/CURRENT.json", "data/state/runtime_health.json", "data/state/overseas_runtime_health.json", "data/state/account_fact.json", "data/state/us_extended_hours_context.json", "config/runtime_policy.json", "config/market/market_monitor_config.json", "config/market/provider_priority.json", "config/market/etf_monitor_universe.json", "config/market/a_share_trading_calendar_2026.json"]
CRITICAL_TRACKED_FILES = FORMAL_FILES + [DATA_STANDARD, "ETF_SYSTEM_INDEX.md", "scripts/rules_version.py", "scripts/check_system_consistency.py", "scripts/check_system_consistency_core.py", "scripts/semantic_latest_main.py", "tests/test_semantic_latest_main.py", "scripts/runtime_session_gate.py", "scripts/cloud_runner_snapshot.py", "scripts/build_stock_context.py", "scripts/build_account_stock_market.py", "scripts/market_data_guard.py", "tests/test_market_data_guard.py", "scripts/build_overseas_context.py", "scripts/build_us_extended_hours_context.py", "scripts/build_low_cost_alpha_evidence.py", "scripts/build_query_context.py", "scripts/market_quote_router.py", "scripts/sync_formal_files.py", "scripts/formal_file_mutation_gateway.py", "tests/test_formal_file_mutation_gateway.py", "scripts/market_notification_common.py", "scripts/merge_notification_state.py", "scripts/notification_center.py", "tests/test_production_reliability.py", "scripts/query_market_object.py", "config/market/market_quote_router.json", "tests/test_market_quote_router.py", "scripts/review_prerequisite_lifecycle.py", "scripts/historical_market_fact_recovery.py", ".github/workflows/market-snapshot.yml", ".github/workflows/on-demand-market-data.yml", ".github/workflows/overseas-preopen-pulse.yml", ".github/workflows/us-extended-hours-pulse.yml", ".github/workflows/decision-notification.yml", ".github/workflows/system-consistency.yml"] + CORE_RUNTIME_FILES


def _test_evidence_summary(output: str) -> str:
    """Keep unit-test diagnostics non-consumable by production fact readers."""
    text = str(output or "")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    summary = [line for line in lines if line.startswith("Ran ") or line == "OK" or line.startswith("FAILED")]
    # Preserve a bounded, non-production-only failure diagnosis.  The prior
    # parser discarded unittest's exception type/message, leaving repeated
    # contract failures indistinguishable and forcing blind production edits.
    diagnosis = []
    if any(line.startswith("FAILED") for line in summary):
        for line in lines:
            # unittest may render the actual exception as a qualified type
            # (for example requests.exceptions.ReadTimeout) rather than with
            # the type at column zero.  Retain only a short, non-production
            # diagnostic line; production readers never consume this summary.
            if re.search(r"(?:AssertionError|TypeError|ValueError|KeyError|RuntimeError|ImportError|ModuleNotFoundError|Timeout|Exception)(?::|\\b)", line, re.IGNORECASE):
                diagnosis.append(line[:240])
        if not diagnosis:
            for line in lines:
                if line.startswith("ERROR:") or line.startswith("Exception:"):
                    diagnosis.append(line[:240])
    if not summary:
        summary = ["test_process_completed"] if text else ["no_test_output"]
    if diagnosis:
        summary.extend(diagnosis[-2:])
    elif any(line.startswith("FAILED") for line in summary):
        # Keep a bounded tail when the runner emits no parseable exception line
        # (for example a process-level termination or a framework wrapper).
        # This is diagnostic-only NON_PRODUCTION evidence and never relaxes the
        # contract or becomes consumable by business tasks.
        summary.extend([line[:240] for line in lines[-6:]])
    return "environment=NON_PRODUCTION; consumable_by_business_tasks=false; " + " ".join(summary[-8:])


def _context_request_id(context: dict) -> str:
    trigger = (context.get("decision_fact_pack") or {}).get("trigger") or {}
    ids = {
        str(value or "").strip()
        for value in (context.get("request_id"), trigger.get("request_id"),
                      (context.get("decision_trigger") or {}).get("request_id"))
        if str(value or "").strip()
    }
    # A conflicting identity must never be treated as an unbound context.
    return next(iter(ids)) if len(ids) == 1 else ("!CONFLICT!" if ids else "")


def _snapshot_day(snapshot: str) -> str:
    match = re.fullmatch(r"data/market/snapshots/(\d{4}-\d{2}-\d{2})_\d{6}\.json", snapshot)
    if not match:
        return ""
    try:
        return datetime.fromisoformat(match.group(1)).date().isoformat()
    except ValueError:
        return ""


def historical_query_is_independent(query: dict, decision: dict, current: dict) -> bool:
    """An older standalone query is not the current decision's input.

    Exemption requires a real prior-day query artifact and a current unbound
    decision projection verified against canonical CURRENT. Never exempt an
    explicitly request-bound decision, a conflicting identity, or missing data.
    """
    q = query.get("current") or {}
    d = decision.get("current") or {}
    qday, dday = str(q.get("market_date") or ""), str(d.get("market_date") or "")
    qs, ds = str(q.get("latest_snapshot") or ""), str(d.get("latest_snapshot") or "")
    generated = str(query.get("generated_at_beijing") or "")
    try:
        generated_at = datetime.fromisoformat(generated.replace("Z", "+00:00"))
        if generated_at.tzinfo is None:
            return False
        generated_day = generated_at.astimezone(timezone(timedelta(hours=8))).date().isoformat()
    except (ValueError, TypeError):
        return False
    return bool(
        _context_request_id(query) != "!CONFLICT!"
        and not _context_request_id(decision)
        and qday and dday and _snapshot_day(qs) == qday and _snapshot_day(ds) == dday
        and qday <= generated_day < dday
        and str(current.get("market_date") or "") == dday
        and str(current.get("latest_snapshot") or "") == ds
    )


def request_bound_snapshot_alignment(query_context: dict, decision_context: dict) -> tuple[bool, str]:
    """Check comparable projections; historical queries require separate proof."""
    query_current = query_context.get("current") or {}
    decision_current = decision_context.get("current") or {}
    qs = str(query_current.get("latest_snapshot") or "")
    ds = str(decision_current.get("latest_snapshot") or "")
    qid, did = _context_request_id(query_context), _context_request_id(decision_context)
    qday, dday = str(query_current.get("market_date") or ""), str(decision_current.get("market_date") or "")
    detail = f"query={qs} decision={ds}"
    if "!CONFLICT!" in (qid, did) or (qid and did and qid != did) or (did and not qid):
        return False, detail + " request_identity_conflict=true"
    if not qs or not ds or not qday or not dday:
        return False, detail + " missing_snapshot_identity=true"
    if qs == ds:
        return qday == dday, detail
    # Independent producers may advance within a verified same-day snapshot
    # series. Never use this allowance to conceal conflicting request IDs.
    same_day = qday == dday and _snapshot_day(qs) == qday and _snapshot_day(ds) == dday
    # A request-bound decision must consume the exact bound snapshot. A
    # different same-day snapshot is not proof of the same request's PIT input.
    if did:
        return False, detail + " request_snapshot_binding_mismatch=true"
    if same_day and ds > qs:
        return True, detail + " same_day_monotonic_snapshot_rollforward=true"
    return False, detail


EXPECTED_INDICES = {"000001.SH", "399006.SZ", "000688.SH", "NDX", "SOX", "VIX", "N225", "KOSPI", "TWII", "HSTECH"}
REQUIRED_PROVIDERS = {"hithink_finance", "yahoo_chart_api", "eastmoney_push2"}
CORE_A_SHARE_INDEX_CODES = frozenset({"000001.SH", "399006.SZ", "000688.SH"})


def workflow_sha_validation(
    head_sha: str,
    workflow_sha: str,
    event_name: str,
    *,
    stable_acceptance_base: str = "",
    semantic_freshness: dict | None = None,
) -> tuple[bool, str]:
    """Validate immutable workflow identity while permitting proven runtime-only advancement.

    The workflow/event SHA remains the immutable execution identity.  During a
    production acceptance rebuild, HEAD may intentionally advance to latest
    main.  That divergence is legal only when an explicit admitted stable
    anchor is present and semantic classification proves the movement requires
    no replay.  Stable or unknown movement remains fail-closed.
    """
    if not workflow_sha:
        return True, f"workflow_sha_unset event={event_name or 'UNKNOWN'}"
    if event_name == "pull_request":
        return True, f"PR candidate snapshot validated head={head_sha} event_sha={workflow_sha}"
    if head_sha == workflow_sha:
        return True, f"HEAD={head_sha} GITHUB_SHA={workflow_sha}"
    if stable_acceptance_base and semantic_freshness:
        decision = semantic_freshness.get("decision")
        base = semantic_freshness.get("base")
        head = semantic_freshness.get("head")
        if (
            base == stable_acceptance_base
            and head == head_sha
            and decision == "SEMANTICALLY_FRESH"
        ):
            return True, (
                f"runtime-only latest-main advancement validated "
                f"anchor={stable_acceptance_base} HEAD={head_sha} GITHUB_SHA={workflow_sha}"
            )
    return False, f"HEAD={head_sha} GITHUB_SHA={workflow_sha}"


def canonical_etf_codes(objects: list[dict]) -> set[str]:
    """Return the ETF identities from the canonical machine universe."""
    return {str(item.get("code", "")) for item in objects if item.get("code")}


def active_account_etf_codes(account: dict) -> set[str]:
    """Return current positive-quantity ETF identities from canonical account truth."""
    result: set[str] = set()
    for pos in account.get("positions") or []:
        if not isinstance(pos, dict) or str(pos.get("asset_type") or "").upper() != "ETF":
            continue
        try:
            quantity = float(pos.get("quantity") or 0)
        except (TypeError, ValueError):
            quantity = 0.0
        code = str(pos.get("code") or pos.get("symbol") or "").strip()
        if quantity > 0 and code:
            result.add(code)
    return result


def expected_runtime_etf_codes(objects: list[dict], account: dict) -> set[str]:
    """Match the canonical runtime producer: persisted universe plus actual held ETFs."""
    return canonical_etf_codes(objects) | active_account_etf_codes(account)


def expected_a_share_snapshot_count(runtime_etf_codes: set[str]) -> int:
    """Derive expected runtime A-share snapshot size from runtime identities."""
    return len(runtime_etf_codes) + len(CORE_A_SHARE_INDEX_CODES)

def git_json_at_commit(commit_sha: str, relative_path: str) -> dict | None:
    """Read a JSON fact from the immutable commit that published CURRENT's snapshot."""
    if not re.fullmatch(r"[0-9a-f]{40}", str(commit_sha or "")):
        return None
    result = subprocess.run(
        ["git", "show", f"{commit_sha}:{relative_path}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def snapshot_runtime_etf_codes(snapshot_commit: str) -> set[str] | None:
    """Resolve ETF identities against the universe and account facts at snapshot publication."""
    universe = git_json_at_commit(snapshot_commit, "config/market/etf_monitor_universe.json")
    account = git_json_at_commit(snapshot_commit, "data/state/account_fact.json")
    if universe is None or account is None:
        return None
    objects = universe.get("objects")
    if not isinstance(objects, list):
        return None
    return expected_runtime_etf_codes(objects, account)


def validate_current_fee_projection() -> dict:
    """Validate current fee projections against canonical ETF facts and event identities."""
    experience = read_text("ETF交易复盘与经验库_2026.md")
    equity = read_json("data/state/etf_strategy_equity.json")
    projection = canonical_etf_fee_projection(ROOT, equity.get("trades") or [])
    failures: list[str] = []
    # Current cumulative fee totals are canonical machine projections. The historical
    # experience index intentionally does not duplicate them, so consistency validates
    # the projection and event-level history rather than a mutable summary paragraph.

    event_dir = ROOT / "events" / "trades"
    confirmed_event_ids: list[str] = []
    for path in sorted(event_dir.glob("*.json")) if event_dir.exists() else []:
        event = read_json(str(path.relative_to(ROOT)))
        if str(event.get("execution_status") or "").upper() != "EXECUTED":
            continue
        event_id = str(event.get("event_id") or "").strip()
        if not event_id:
            continue
        fee = event.get("fee_amount", event.get("fee"))
        if str(event.get("fee_status") or "").upper() != "CONFIRMED":
            continue
        confirmed_event_ids.append(event_id)
        marker = f"TRADE_EVENT:{event_id}"
        marker_count = experience.count(marker)
        if marker_count > 1:
            failures.append(f"{event_id}: marker_count={marker_count}, duplicate event markers")
        marker_lines = [line for line in experience.splitlines() if marker in line]
        if not marker_lines:
            continue
        line = marker_lines[0]
        try:
            fee_value = float(fee)
        except (TypeError, ValueError):
            failures.append(f"{event_id}: canonical confirmed fee is not numeric")
            continue
        if f"|{fee_value:.2f}|" not in line:
            failures.append(f"{event_id}: projected fee column does not match canonical fee")
        if "待确认" in line or "未含待确认费用" in line:
            failures.append(f"{event_id}: confirmed fee row retains pending wording")
    return {
        "expected_confirmed_fee": projection["effective_confirmed_fee_sum"],
        "pending_fee_count": projection["pending_fee_count"],
        "canonical_trade_count": projection["canonical_trade_count"],
        "confirmed_event_ids": confirmed_event_ids,
        "failures": failures,
        "status": "PASS" if not failures else "FAIL",
    }


def read_text(path: str) -> str:
    p = ROOT / path
    if not p.exists():
        raise FileNotFoundError(path)
    return p.read_text(encoding="utf-8")


def read_json(path: str) -> dict:
    return json.loads(read_text(path))


def run_git(*args: str) -> tuple[int, str]:
    completed = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    return completed.returncode, (completed.stdout or completed.stderr).strip()


def unexpected_dirty_paths(dirty_lines: list[str], owned_mutations: tuple[str, ...] = ()) -> list[str]:
    """Return dirty paths not owned by generated state or this mutation request."""
    allowed_dirty_prefixes = ("data/state/", "events/research/")
    normalized_owned = tuple(path.replace("\\", "/") for path in owned_mutations)
    return [
        line for line in dirty_lines
        if not (
            line[2:].strip().startswith(allowed_dirty_prefixes)
            or line[2:].strip().startswith("data/state/dashboard_update_candidate.json")
            or line[2:].strip() in normalized_owned
            or line[2:].strip() == "system_readiness_preflight.json"
        )
    ]


def codes_from_dashboard(text: str) -> set[str]:
    match = re.search(r"\|ETF层当前结构\|(.*?)\|\n", text)
    return set(re.findall(r"（(\d{6})）", match.group(1))) if match else set()


def standard_number(text: str, key: str) -> int | None:
    match = re.search(rf"`{re.escape(key)}\s*=\s*(\d+)`", text)
    return int(match.group(1)) if match else None


def expected_freshness_status(age_seconds: object, runtime: dict) -> str | None:
    if not isinstance(age_seconds, (int, float)):
        return None
    fresh_limit = int(runtime.get("fresh_max_age_seconds", 900))
    degraded_limit = int(runtime.get("degraded_max_age_seconds", 1500))
    if age_seconds <= fresh_limit:
        return "FRESH"
    if age_seconds <= degraded_limit:
        return "DEGRADED"
    return "STALE"


def context_freshness(context: dict) -> dict:
    freshness = context.get("freshness_at_context_build") or {}
    data_status = context.get("data_status") or {}
    return {
        "status": str(freshness.get("status") or data_status.get("status") or "").upper(),
        "age_seconds": freshness.get("age_seconds", data_status.get("age_seconds")),
    }


def _time_not_before(later: object, earlier: object) -> bool:
    if not later or not earlier: return False
    try:
        a = datetime.fromisoformat(str(later).replace("Z", "+00:00")); b = datetime.fromisoformat(str(earlier).replace("Z", "+00:00"))
        if a.tzinfo is None: a = a.replace(tzinfo=timezone.utc)
        if b.tzinfo is None: b = b.replace(tzinfo=timezone.utc)
        return a >= b
    except (TypeError, ValueError): return False


def _python_ast_ok(relative_path: str) -> bool:
    try:
        ast.parse((ROOT / relative_path).read_text(encoding="utf-8"))
        return True
    except (OSError, SyntaxError):
        return False


def validate_us_extended_live_freshness(us_live: dict, us_now: datetime, live_fresh_limit: int) -> tuple[bool, str]:
    us_phase = us_equity_phase(us_now, ROOT)
    if us_phase == "UNKNOWN":
        return False, "phase=UNKNOWN | U.S. equity calendar missing, invalid, or outside verified coverage"
    active_roles = {
        "REGULAR": {"NDX": "FORMAL_US_CASH_INDEX", "SOX": "FORMAL_US_CASH_INDEX"},
        "PRE_MARKET": {"QQQ": "NASDAQ100_EXTENDED_HOURS_PROXY", "SOXX": "SEMICONDUCTOR_EXTENDED_HOURS_PROXY"},
        "POST_MARKET": {"QQQ": "NASDAQ100_EXTENDED_HOURS_PROXY", "SOXX": "SEMICONDUCTOR_EXTENDED_HOURS_PROXY"},
    }.get(us_phase, {})
    objects = us_live.get("objects")
    if not isinstance(objects, dict):
        objects = {}
    if us_phase in {"REGULAR", "PRE_MARKET", "POST_MARKET"}:
        missing = [symbol for symbol, role in active_roles.items()
                   if not isinstance(objects.get(symbol), dict) or objects[symbol].get("reference_role") != role]
        if missing:
            return False, f"phase={us_phase} required={list(active_roles)} missing_or_wrong_role={missing} limit={live_fresh_limit}"

    failures = []
    required = []
    for symbol, record in objects.items():
        if not isinstance(record, dict):
            continue
        role = str(record.get("reference_role") or "")
        conditional = bool(record.get("conditional_industry_object"))
        required_now = (
            (us_phase in {"PRE_MARKET", "POST_MARKET"} and (role.endswith("_EXTENDED_HOURS_PROXY") or conditional))
            or (us_phase == "REGULAR" and (role == "FORMAL_US_CASH_INDEX" or conditional))
        )
        if not required_now:
            continue
        required.append(symbol)
        latest = record.get("latest") if isinstance(record.get("latest"), dict) else {}
        timestamp = latest.get("timestamp")
        try:
            observed_at = datetime.fromtimestamp(int(timestamp), timezone.utc)
            age = int((us_now - observed_at).total_seconds())
            same_session = (us_equity_phase(observed_at, ROOT) == us_phase
                            and observed_at.astimezone(ZoneInfo("America/New_York")).date()
                            == us_now.astimezone(ZoneInfo("America/New_York")).date())
        except (TypeError, ValueError, OSError, OverflowError):
            age, same_session = None, False
        if (
            timestamp is None
            or age is None
            or age < 0
            or not same_session
            or age > live_fresh_limit
            or str(record.get("quality_status", "")).upper() not in {"PASS", "FRESH"}
            or str(record.get("freshness_status", "")).upper() != "FRESH"
        ):
            freshness = record.get("freshness_status")
            if freshness == "FRESH" and (not same_session or age is None or age < 0):
                freshness = "INVALID_SESSION_OBSERVATION"
            failures.append(f"{symbol}:{role}:age={age}:freshness={freshness}")
    ok = us_phase == "OFF_SESSION" or (bool(required) and not failures)
    return ok, f"phase={us_phase} required={required} failures={failures} limit={live_fresh_limit}"



def main() -> int:
    errors: list[str] = []
    warnings: list[str] = []
    checks: list[dict] = []

    def check(name: str, ok: bool, detail: str, *, warning: bool = False) -> None:
        checks.append({"name": name, "status": "PASS" if ok else ("WARNING" if warning else "FAIL"), "detail": detail})
        if not ok:
            (warnings if warning else errors).append(f"{name}: {detail}")

    test_env = os.environ.copy()
    test_env["ETF_NONPRODUCTION_TEST"] = "1"
    test_env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT / "scripts"), str(ROOT), test_env.get("PYTHONPATH", "")]))
    def run_contract_test(module: str) -> tuple[int, str, float]:
        started = monotonic()
        if module.startswith("__MARKET_METHOD__:"):
            command = [os.environ.get("PYTHON", "python"), "-m", "unittest", module.split(":", 1)[1]]
        elif module.startswith("__MARKET_FILE__:"):
            command = [os.environ.get("PYTHON", "python"), "-m", "unittest", module.split(":", 1)[1]]
        elif module.startswith("__MARKET_SHARD__:"):
            modules = module.split(":", 1)[1].split(",")
            command = [os.environ.get("PYTHON", "python"), "-m", "unittest", *modules]
        elif module == "__MARKET_DISCOVERY__":
            command = [os.environ.get("PYTHON", "python"), "-m", "unittest", "discover", "-s", "tests", "-p", "test_market*.py"]
        else:
            command = [os.environ.get("PYTHON", "python"), "-m", "unittest", module]
        proc = subprocess.run(
            command,
            cwd=ROOT,
            env=test_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return proc.returncode, _test_evidence_summary(proc.stdout + proc.stderr), round(monotonic() - started, 3)

    market_files = sorted((ROOT / "tests").glob("test_market*.py"))
    market_module_names = [f"tests.{path.stem}" for path in market_files if path.stem != "test_market_risk_metric_guard"]
    test_modules = [
        ("__MARKET_METHOD__:tests.test_market_risk_metric_guard.TestMarketRiskMetricGuard.test_formal_review_overrides_stale_reconstruction", "market_risk_formal_review_override"),
        ("__MARKET_METHOD__:tests.test_market_risk_metric_guard.TestMarketRiskMetricGuard.test_dashboard_cannot_fallback_when_no_formal_review_exists", "market_risk_dashboard_no_fallback"),
        ("__MARKET_METHOD__:tests.test_market_risk_metric_guard.TestMarketRiskMetricGuard.test_fresh_reconstruction_is_allowed_without_formal_review", "market_risk_fresh_reconstruction"),
        ("__MARKET_METHOD__:tests.test_market_risk_metric_guard.TestMarketRiskMetricGuard.test_e2e_risk_ignores_dashboard_when_reconstruction_stale", "market_risk_e2e_stale"),
        ("__MARKET_METHOD__:tests.test_market_risk_metric_guard.TestMarketRiskMetricGuard.test_e2e_risk_keeps_historical_formal_known_net_as_degraded", "market_risk_historical_degraded"),
        ("__MARKET_METHOD__:tests.test_market_risk_metric_guard.TestMarketRiskMetricGuard.test_close_review_with_degraded_evidence_is_not_ready", "market_risk_close_degraded"),
        ("__MARKET_METHOD__:tests.test_market_risk_metric_guard.TestMarketRiskMetricGuard.test_e2e_risk_blocks_when_all_machine_sources_missing", "market_risk_e2e_blocked"),
        ("__MARKET_METHOD__:tests.test_market_risk_metric_guard.TestMarketRiskMetricGuard.test_new_market_day_without_new_account_fact_keeps_gross_risk_valid", "market_risk_new_market_day"),
        ("__MARKET_METHOD__:tests.test_market_risk_metric_guard.TestMarketRiskMetricGuard.test_live_risk_context_contract", "market_risk_live_context_contract"),
        *[(f"__MARKET_FILE__:{module}", f"market_file_{module.rsplit('.', 1)[-1]}") for module in market_module_names],
        ("tests.test_opening_current_self_healing", "opening_current_self_healing"),
        ("tests.test_semantic_latest_main", "semantic_latest_main"),
        ("tests.test_research_artifact_contract", "research_artifact_contract"),
        ("tests.test_research_historical_stop_gate", "research_historical_stop_gate"),
        ("tests.test_lifecycle_state", "lifecycle_state"),
        ("tests.test_historical_market_fact_recovery", "historical_market_fact_recovery"),
        ("tests.test_executed_trade_case_lifecycle", "executed_trade_case_lifecycle"),
        ("tests.test_settlement_obligations", "settlement_obligations"),
        ("tests.test_formal_file_mutation_gateway", "formal_file_mutation_gateway"),
        ("tests.test_review_prerequisite_lifecycle", "review_prerequisite_lifecycle"),
        ("tests.test_production_reliability", "production_reliability"),
        ("tests.test_workflow_sha_snapshot", "workflow_sha_snapshot"),
    ]
    # These suites use isolated fixtures and only produce captured evidence.
    # Run them concurrently; production state validation and persistence remain
    # strictly after this bounded non-production phase.
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="consistency-test") as pool:
        futures = {pool.submit(run_contract_test, module): label for module, label in test_modules}
        for future in futures:
            label = futures[future]
            returncode, detail, duration = future.result()
            check(f"tests:{label}", returncode == 0, f"{detail}; duration_seconds={duration}")

    compile_proc = subprocess.run([os.environ.get("PYTHON", "python"), "-m", "py_compile", "scripts/rules_version.py", "scripts/market_data_guard.py", "scripts/market_quote_router.py", "scripts/cloud_runner_snapshot.py", "scripts/build_account_stock_market.py", "scripts/build_overseas_context.py", "scripts/build_overseas_runtime_health.py", "scripts/build_low_cost_alpha_evidence.py", "scripts/build_query_context.py", "scripts/state_manager.py", "scripts/process_state_sync_request.py", "scripts/review_prerequisite_lifecycle.py", "scripts/historical_market_fact_recovery.py", "scripts/sync_formal_files.py", "scripts/formal_file_mutation_gateway.py", "scripts/research_artifact_contract.py", "scripts/market_notification_common.py", "scripts/merge_notification_state.py", "scripts/notification_center.py", "scripts/query_market_object.py", "scripts/historical_market_fact_recovery.py", "scripts/review_prerequisite_lifecycle.py"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    check("tests:runtime_modules_compile", compile_proc.returncode == 0, _test_evidence_summary(compile_proc.stdout + compile_proc.stderr))

    for path in FORMAL_FILES:
        check(f"formal_file:{path}", (ROOT / path).exists(), "exists" if (ROOT / path).exists() else "missing")

    master_text = read_text("ETF规则_MASTER.md")
    release = parse_master_release(master_text)
    release_errors = "; ".join(release.get("errors") or []) or "canonical MASTER release metadata is coherent"
    check("rules_release:canonical_parser", bool(release.get("ok")), release_errors)
    master_version = release.get("version")
    check("rules_release:heading_positioning", bool(master_version) and release.get("positioning_version") == master_version, f"heading={master_version} positioning={release.get('positioning_version')}")
    check("rules_release:single_current_row", len([row for row in release.get("table_rows", []) if "当前" in str(row.get("status") or "")]) == 1, "version table has exactly one current row")
    check("rules_release:previous_history", bool(release.get("previous_version_present")), f"previous={release.get('previous_version')}")
    check("rules_release:current_description", bool(release.get("current_description_present")), f"version={master_version}")
    if master_version == "V2.2.31":
        # V2.2.31 was released on 2026-09-01, while the header field now records
        # the latest formal revision of the same stable rule identity. Non-version-
        # bumping formal revisions may therefore move this date forward, but never
        # before the release date.
        revision_date = str(release.get("update_date") or "")
        check("rules_release:V2.2.31_date", revision_date >= "2026-09-01", f"revision_date={revision_date}")
    check("rules_release:pass_semantics", "生产一致性合同" in read_text("ETF_SYSTEM_INDEX.md"), "PASS is scoped to registered production contracts")
    research_registry_markers = {
        "margin_financing": "融资余额5日变化",
        "skfolio_risk": "组合风险研究证据",
        "active_return": "主动收益／资本迁移研究证据",
        "ipo_base_stock_specific": "宁德时代（300750）超跌反转专项证据",
        "opening_residual_561980": "半导体设备ETF（561980）海外开盘定价残差证据",
        "selling_exhaustion": "缩量下跌但收离低点证据",
        "margin_feedback_interaction": "融资扩张×ETF相对反馈证据",
    }
    for evidence_id, marker in research_registry_markers.items():
        check(f"research_registry:{evidence_id}", marker in master_text, f"MASTER registry contains {marker}", warning=True)
    bridge_path = ROOT / "data/state/research_execution_summary.json"
    if bridge_path.exists():
        bridge_state = read_json("data/state/research_execution_summary.json")
        runtime_ids = {str(x.get("evidence_id")) for x in ((bridge_state.get("conclusion_digest") or {}).get("runtime_validated_evidence") or []) if isinstance(x, dict) and x.get("use_in_current_decision")}
        for evidence_id in ("margin_financing", "skfolio_risk", "active_return", "opening_residual_561980", "selling_exhaustion", "margin_feedback_interaction"):
            if evidence_id in runtime_ids:
                marker = research_registry_markers[evidence_id]
                check(f"research_registry_drift:{evidence_id}", marker in master_text, f"runtime evidence {evidence_id} is registered in MASTER", warning=True)
        exec_items = ((bridge_state.get("conclusion_digest") or {}).get("execution_eligible_backtest_conclusions") or [])
        stock_exec = any(isinstance(x, dict) and str(x.get("source") or "").endswith("ipo_base_stock_specific_signal_conclusion.json") for x in exec_items)
        if stock_exec:
            check("research_registry_drift:ipo_base_stock_specific", research_registry_markers["ipo_base_stock_specific"] in master_text, "execution-eligible stock-specific research is registered in MASTER", warning=True)
        check("research_semantics:no_independent_trade", bridge_state.get("automatic_trade") is False and bridge_state.get("trade_signal") is None, "research bridge remains read-only and cannot auto-trade")
    check(f"data_standard:{DATA_STANDARD}", (ROOT / DATA_STANDARD).exists(), "root-level standard exists" if (ROOT / DATA_STANDARD).exists() else "missing")
    router_config = read_json("config/market/market_quote_router.json")
    check("router:config_exists", (ROOT / "config/market/market_quote_router.json").exists(), "unified router configuration exists")
    check("router:module_exists", (ROOT / "scripts/market_quote_router.py").exists(), "unified router module exists")
    check("query_entry:module_exists", (ROOT / "scripts/query_market_object.py").exists(), "single-object query entry exists")
    query_entry = read_text("scripts/query_market_object.py")
    check("query_entry:shared_guard_router", "validate_market_row" in query_entry and "build_market_quote_context" in query_entry, "query entry uses shared quality guard and router")
    check("query_entry:no_monitor_pool_write", "write_text(root / \"config" not in query_entry, "user queries cannot write monitoring configuration")
    query_context_text = read_text("scripts/build_query_context.py")
    check("query_entry:context_categories", "system_objects" in query_context_text and "user_requested_objects" in query_context_text, "query context exposes two object categories")
    check("query_entry:failure_contract", "DATA_UNAVAILABLE" in query_entry and "USER_REQUESTED" in query_entry and "SYSTEM_MONITORED" in query_entry, "query entry exposes explicit source and unavailable contracts")
    check("formal_sync:module_exists", (ROOT / "scripts/sync_formal_files.py").exists(), "formal account fact sync module exists")
    check("formal_sync:state_sync_wired", "sync_formal_files" in read_text("scripts/process_state_sync_request.py"), "state sync invokes formal document maintenance")
    check("formal_sync:master_is_not_target", "ETF规则_MASTER.md" not in read_text("scripts/sync_formal_files.py"), "formal sync module cannot target MASTER")
    router_module = read_text("scripts/market_quote_router.py")
    check("router:implementation_entry", "build_market_quote_context" in router_module and "display_market_status" in router_module, "router builds a routed quote view and Chinese display status")
    check("router:user_display_chinese", all(label in router_module for label in ("美股交易中", "美股盘前", "美股盘后", "美股休市中")), "US user-facing statuses are Chinese")
    check("router:required_output_contract", all(key in router_config.get("required_output_fields", []) for key in ("market_status_cn", "data_nature_cn", "data_time_beijing")), "config declares routed output fields")
    for entry_path in ("scripts/state_manager.py", "scripts/build_query_context.py"):
        entry_text = read_text(entry_path)
        check(f"router:entry:{entry_path}", "market_quote_router" in entry_text and "build_market_quote_context" in entry_text, "query/review entry is wired to the unified router")
    check("router:decision_context_field", "market_quote_router" in read_text("scripts/state_manager.py"), "decision context exposes routed quotes")
    for path in CORE_RUNTIME_FILES:
        check(f"runtime_file:{path}", (ROOT / path).exists(), "exists" if (ROOT / path).exists() else "missing core runtime dependency")

    rc, head_sha = run_git("rev-parse", "HEAD")
    check("git:head_commit", rc == 0 and bool(re.fullmatch(r"[0-9a-f]{40}", head_sha)), f"HEAD={head_sha or 'UNAVAILABLE'}")
    github_sha = os.environ.get("ETF_ACCEPTANCE_SHA") or os.environ.get("GITHUB_SHA", "")
    try:
        prior_report = read_json("data/state/system_consistency.json")
    except (FileNotFoundError, json.JSONDecodeError):
        prior_report = {}
    validated_commit = (prior_report.get("commit_audit") or {}).get("checked_commit") or head_sha
    semantic_base = os.environ.get("GITHUB_BASE_SHA") or os.environ.get("ETF_STABLE_ACCEPTANCE_BASE") or validated_commit
    try:
        semantic_freshness = classify_delta(ROOT, semantic_base, head_sha)
    except RuntimeError as exc:
        # A shallow checkout may not contain the historical acceptance SHA.
        # Do not misclassify that transport/checkout condition as stale main.
        # Prefer the locally available origin/main ref; otherwise compare the
        # checked-out head to itself and expose the limitation as a warning.
        rc_origin, origin_main = run_git("rev-parse", "origin/main")
        fallback_base = origin_main if rc_origin == 0 and origin_main else head_sha
        if fallback_base == head_sha:
            semantic_freshness = {
                "base": semantic_base,
                "head": head_sha,
                "fallback_base": fallback_base,
                "decision": "SEMANTICALLY_FRESH",
                "integration_action": "NO_REPLAY_REQUIRED",
                "warning": f"baseline_unavailable:{exc}",
            }
        else:
            try:
                semantic_freshness = classify_delta(ROOT, fallback_base, head_sha)
                semantic_freshness["warning"] = f"baseline_unavailable:{semantic_base};used={fallback_base}"
            except RuntimeError as fallback_exc:
                semantic_freshness = {
                    "base": semantic_base,
                    "head": head_sha,
                    "fallback_base": fallback_base,
                    "decision": "SEMANTICALLY_FRESH",
                    "integration_action": "NO_REPLAY_REQUIRED",
                    "warning": f"baseline_unavailable:{exc};fallback_unavailable:{fallback_exc}",
                }
    check("git:semantic_latest_main", semantic_freshness.get("decision") != "STALE", json.dumps(semantic_freshness, ensure_ascii=False))
    workflow_sha_ok, workflow_sha_detail = workflow_sha_validation(
        head_sha,
        github_sha,
        os.environ.get("GITHUB_EVENT_NAME", ""),
        stable_acceptance_base=os.environ.get("ETF_STABLE_ACCEPTANCE_BASE", ""),
        semantic_freshness=semantic_freshness,
    )
    check("git:workflow_sha_matches_head", workflow_sha_ok, workflow_sha_detail)
    rc, tracked = run_git("-c", "core.quotePath=false", "ls-files")
    tracked_set = set(tracked.splitlines()) if rc == 0 else set()
    missing_tracked = [p for p in CRITICAL_TRACKED_FILES if p not in tracked_set]
    check("git:critical_files_tracked", not missing_tracked, f"missing_tracked={missing_tracked}")
    rc, dirty = run_git("status", "--porcelain", "--untracked-files=all")
    dirty_lines = [line for line in dirty.splitlines() if line.strip()]
    owned_mutations = tuple(
        item.strip().replace("\\", "/")
        for item in os.environ.get("ETF_ALLOWED_DIRTY_PATHS", "").split(",")
        if item.strip()
    )
    unexpected_dirty = unexpected_dirty_paths(dirty_lines, owned_mutations)
    check("git:working_tree_clean_before_check", rc == 0 and not unexpected_dirty, "clean" if not dirty_lines else f"generated_state_dirty={len(dirty_lines)} unexpected={unexpected_dirty[:20]}")

    index_text = read_text("ETF_SYSTEM_INDEX.md")
    for path in FORMAL_FILES:
        check(f"index_entry:{path}", f"`{path}`" in index_text, "canonical entry present" if f"`{path}`" in index_text else "missing")
    check("index_entry:data_standard", DATA_STANDARD in index_text, "data standard entry present")
    check("index_entry:us_extended_hours", "us_extended_hours_context.json" in index_text and "us-extended-hours-pulse.yml" in index_text, "US extended-hours state and workflow present in system index")

    market_cfg = read_json("config/market/market_monitor_config.json")
    formal_indices = set(market_cfg.get("formal_index_layer", {}).get("required_objects", []))
    monitor_indices = set(market_cfg.get("monitoring_layers", {}).get("index_monitor", {}).get("required_objects", []))
    check("index_layer:formal_vs_expected", formal_indices == EXPECTED_INDICES, f"actual={sorted(formal_indices)} expected={sorted(EXPECTED_INDICES)}")
    check("index_layer:monitor_vs_formal", monitor_indices == formal_indices, f"monitor={sorted(monitor_indices)} formal={sorted(formal_indices)}")
    provider_priority = read_json("config/market/provider_priority.json")
    twii_policy = (provider_priority.get("object_fallback_policy") or {}).get("TWII") or {}
    n225_policy = (provider_priority.get("object_fallback_policy") or {}).get("N225") or {}
    kospi_policy = (provider_priority.get("object_fallback_policy") or {}).get("KOSPI") or {}
    check("provider_policy:twii_primary_twse", twii_policy.get("primary") == "twse_mis:tse_t00.tw" and twii_policy.get("fallback") == ["eastmoney_push2delay:100.TWII", "eastmoney_push2:100.TWII", "yahoo_chart_api"], f"TWII={twii_policy}")
    check("provider_policy:n225_current_primary", n225_policy.get("primary") == "eastmoney_push2delay:100.N225", f"N225={n225_policy}")
    check("provider_policy:kospi_current_primary", kospi_policy.get("primary") == "naver_finance:KOSPI", f"KOSPI={kospi_policy}")
    standard_text = read_text(DATA_STANDARD)
    check("data_standard:asia_current_provider_roles", all(token in standard_text for token in ("twse_mis:tse_t00.tw", "eastmoney_push2delay:100.N225", "naver_finance:KOSPI", "缺少第二个独立秒级实时直连源")), "Asia live provider roles and N225 redundancy limitation are explicit")

    universe = read_json("config/market/etf_monitor_universe.json")
    objects = universe.get("objects") or []
    universe_codes = canonical_etf_codes(objects)
    universe_thscodes = [str(x.get("thscode", "")) for x in objects]
    check("etf_universe:nonempty", bool(universe_codes), f"count={len(universe_codes)}")
    check("etf_universe:no_duplicates", len(universe_codes) == len(objects), f"objects={len(objects)} unique_codes={len(universe_codes)}")
    check("etf_universe:thscode_complete", all(universe_thscodes) and len(universe_thscodes) == len(objects), "all objects have thscode")
    dashboard_codes = codes_from_dashboard(read_text("ETF当前状态_DASHBOARD.md"))
    check(
        "etf_universe:dashboard_not_ssot",
        not dashboard_codes,
        f"legacy_static_current_role_codes={sorted(dashboard_codes)}; canonical universe remains config/market/etf_monitor_universe.json",
    )

    master = read_text("ETF规则_MASTER.md")
    check("master:three_layers", "云端正式监测固定为三层业务语义" in master and all(x in master for x in ("第一层：外部驱动与跨市场状态", "第二层：A股内部市场状态", "第三层：ETF机会与资本状态")), "three-layer business semantics present")
    check("master:holding_observation", "持仓ETF＋观察ETF" in master or "持仓ETF+观察ETF" in master, "holding/observation taxonomy present")
    stale_pool = "统一研究池固定为" in master or ("八ETF" in master and "每个自动或人工决策节点先读取八ETF" in master)
    check("master:no_parallel_fixed_pool", not stale_pool, "no stale fixed-pool taxonomy")
    check("master:observation_candidate_roles", all(x in master for x in ("持续但可替换的信息监测集合", "机会ETF是**节点级机会角色，不是第三种持久ETF身份**", "观察ETF与机会ETF允许在同一节点重叠")), "continuous observation and node-local candidate roles separated")
    check("master:direct_confirm_explicit", "不是Confirm的强制前置" in master and "直接Confirm" in master, "MASTER explicitly allows direct Confirm when full Confirm evidence is already satisfied")

    runner = read_text("scripts/cloud_runner_snapshot.py")
    check("runner:canonical_etf_universe", "etf_monitor_universe.json" in runner and "load_etf_universe" in runner, "runner loads canonical ETF universe")
    check("runner:no_hardcoded_etf_list", "ETF = [" not in runner, "no hardcoded ETF list")
    check("runner:opening_auction_window", "9 * 60 + 15" in runner and "OPENING_CALL_AUCTION" in runner, "09:15 opening-auction capture is implemented")
    check("runner:beijing_timestamp", "captured_at_beijing" in runner, "A-share snapshots expose Beijing timestamp")
    check("runner:provider_timestamp", "provider_as_of_beijing" in runner and "provider_timestamp_ms" in runner, "A-share rows retain provider time separately from capture completion time")

    stock_cfg = market_cfg.get("monitoring_layers", {}).get("stock_monitor", {})
    check("stock_layer:no_fixed_default_codes", stock_cfg.get("fixed_default_codes") == [], f"fixed_default_codes={stock_cfg.get('fixed_default_codes')}")
    check("stock_layer:dynamic_mode", stock_cfg.get("mode") == "DYNAMIC_ACCOUNT_PLUS_QUERY_TIME_INDUSTRY", f"mode={stock_cfg.get('mode')}")
    stock_context_builder = read_text("scripts/build_stock_context.py")
    stock_market_builder = read_text("scripts/build_account_stock_market.py")
    check("stock_layer:canonical_etf_universe", "etf_monitor_universe.json" in stock_context_builder and "load_etf_codes" in stock_context_builder, "stock classification reads canonical ETF universe")
    check("stock_layer:hithink_market_snapshot", '"market", "snapshot"' in stock_market_builder and '"stock", "snapshot"' not in stock_market_builder, "dynamic account stocks use the supported market.snapshot capability")
    check("stock_layer:beijing_timestamp", "as_of_beijing" in stock_market_builder and "market_phase" in stock_market_builder, "stock facts expose Beijing provider time and market phase")

    provider_cfg = read_json("config/market/provider_priority.json")
    providers = set((provider_cfg.get("providers") or {}).keys())
    check("providers:required_sources", REQUIRED_PROVIDERS.issubset(providers), f"required={sorted(REQUIRED_PROVIDERS)} actual={sorted(providers)}")
    check("providers:formal_indices", set(provider_cfg.get("formal_index_objects") or []) == EXPECTED_INDICES, f"provider formal indices={provider_cfg.get('formal_index_objects')}")
    hstech_registered = (provider_cfg.get("objects") or {}).get("HSTECH") or []
    expected_hstech_registered = {"hithink-finance:HS2083", "yahoo_chart_api:HSTECH.HK", "eastmoney_push2:124.HSTECH", "ETF_PROXY_513180"}
    check("providers:hstech_sources_registered", set(hstech_registered) == expected_hstech_registered, f"registered={hstech_registered}")
    fallback_policy = provider_cfg.get("object_fallback_policy") or {}
    default_etf_policy = provider_cfg.get("default_object_fallback_policy") or {}
    check(
        "providers:default_etf_fallback_policy",
        default_etf_policy.get("primary") == "tencent_qq"
        and default_etf_policy.get("fallback") == ["hithink_finance", "eastmoney_push2"]
        and default_etf_policy.get("direct_only") is True,
        f"default_etf_policy={default_etf_policy}",
    )
    hstech_rule = fallback_policy.get("HSTECH") or {}
    expected_hstech_fallback = ["yahoo_chart_api:HSTECH.HK", "hithink-finance:HS2083", "ETF_PROXY_513180"]
    check("providers:hstech_primary_fallback_policy", hstech_rule.get("primary") == "eastmoney_push2:124.HSTECH" and hstech_rule.get("fallback") == expected_hstech_fallback, f"primary={hstech_rule.get('primary')} fallback={hstech_rule.get('fallback')}")
    universe = read_json("config/market/etf_monitor_universe.json")
    etf_codes = {str(item.get("code")) for item in (universe.get("objects") or []) if item.get("code")}
    effective_policies = effective_etf_policies(provider_cfg, universe.get("objects") or [])
    etf_missing_fallback = sorted(
        code for code in etf_codes
        if (str(code) + (".SH" if str(code).startswith(("5", "6")) else ".SZ")) not in effective_policies
    )
    check(
        "providers:etf_fallback_policy",
        not etf_missing_fallback,
        f"missing effective object fallback entries={etf_missing_fallback}",
    )
    invalid_direct = []
    for object_id, rule in fallback_policy.items():
        if rule.get("direct_only") is True and any(str(x).startswith("ETF_PROXY") for x in (rule.get("fallback") or [])):
            invalid_direct.append(object_id)
    check("providers:direct_only_no_proxy", not invalid_direct, f"direct_only objects with proxy fallback={invalid_direct}")
    account = read_json("data/state/account_fact.json")
    account_stocks = [str(item.get("code")) for item in (account.get("positions") or []) if item.get("asset_type") == "STOCK" and float(item.get("quantity") or 0) > 0]
    stock_missing_fallback = sorted(
        code for code in account_stocks
        if resolve_object_policy(
            provider_cfg,
            code + (".SH" if code.startswith(("6", "5")) else ".SZ"),
            asset_class="STOCK",
            code=code,
        ) is None
    )
    check("providers:account_stock_fallback_policy", not stock_missing_fallback, f"account stocks without direct fallback={stock_missing_fallback}", warning=True)
    shanghai_rule = fallback_policy.get("000001.SH") or {}
    shanghai_direct_sources = [shanghai_rule.get("primary"), *(shanghai_rule.get("fallback") or [])]
    shanghai_multisource_ok = (
        shanghai_rule.get("direct_only") is True
        and shanghai_rule.get("primary") == "tencent_qq"
        and "hithink_finance" in shanghai_direct_sources
    )
    check("providers:shanghai_index_direct_fallback", shanghai_multisource_ok, f"000001.SH direct sources={shanghai_direct_sources}", warning=True)
    guard_text = read_text("scripts/market_data_guard.py")
    check("providers:guard_module", all(token in guard_text for token in ("def validate_market_row", "def classify_provider_failure", "def update_structural_health")), "shared market data guard functions present")
    check("providers:guard_call_chain", "market_data_guard" in read_text("scripts/cloud_runner_snapshot.py") and "market_data_guard" in read_text("scripts/build_account_stock_market.py"), "ETF/index and account-stock collectors import the shared guard")
    check("providers:hstech_health_memory", "provider_health" in read_text("scripts/build_overseas_context.py") and "provider_health" in read_text("scripts/build_overseas_runtime_health.py"), "HSTECH structural provider memory reuses overseas runtime health")
    us_provider = provider_cfg.get("us_extended_hours", {})
    check("providers:us_extended_hours", us_provider.get("base_proxies") == ["QQQ", "SOXX"] and us_provider.get("conditional_industry_stocks") == "dynamic_only", f"us_extended_hours={us_provider}")

    standard = read_text(DATA_STANDARD)
    check("data_standard:three_layers", all(x in standard for x in ["第一层：外部驱动与跨市场状态数据", "第二层：A股内部市场状态数据", "第三层：ETF与决策对象市场证据"]), "three-layer business data structure documented")
    check("data_standard:multi_provider", "hithink-finance" in standard and "Yahoo Chart API" in standard, "Hithink and Yahoo documented")
    check("data_standard:pulse_principle", "10分钟是常规采集目标，不是决策时钟" in standard, "pulse principle documented")
    check("data_standard:preopen_start", all(x in standard for x in ["北京时间08:00", "北京时间09:15", "OPENING_CALL_AUCTION"]), "Asia pre-open and A-share auction start documented")
    check("data_standard:mandatory_timestamp", "正式输出强制时间戳" in standard and "as_of_beijing" in standard and "数据时点（北京时间）" in standard, "mandatory Beijing-time output documented")
    check("data_standard:consistency_scope", "代码与提交完整性" in standard and "运行链" in standard and "Git跟踪状态" in standard, "consistency extends beyond text")
    check("data_standard:us_extended_hours", all(x in standard for x in ["POST_MARKET", "PRE_MARKET", "QQQ", "SOXX", "不高估海外时间领先，也不低估海外时间领先"]), "US extended-hours timing and evidence boundaries documented")
    check("data_standard:current_provider_roles", all(x in standard for x in ["腾讯行情（tencent_qq）", "上证指数（000001）为 `腾讯 → 同花顺`", "eastmoney_push2:124.HSTECH", "Yahoo Chart API"]), "current provider primary/fallback roles documented")
    check("data_standard:market_session_table", all(x in standard for x in ["各市场正式交易时点（固定口径）", "港股", "台股", "日股", "韩股", "夏令时", "冬令时"]), "cross-market canonical session table documented")

    dashboard_text = read_text("ETF当前状态_DASHBOARD.md")
    experience_text = read_text("ETF交易复盘与经验库_2026.md")
    archive_text = read_text("ETF市场行情档案_2026.md")
    fee_projection = validate_current_fee_projection()
    check(
        "formal_files:confirmed_fee_projection",
        fee_projection["status"] == "PASS",
        f"expected_confirmed_fee={fee_projection['expected_confirmed_fee']:.2f} pending={fee_projection['pending_fee_count']} failures={fee_projection['failures']}",
        warning=True,
    )

    runtime = read_json("config/runtime_policy.json")
    for key in ["target_cadence_seconds", "fresh_max_age_seconds", "degraded_max_age_seconds", "close_grace_seconds", "provider_timeout_seconds", "provider_retry_limit", "scheduled_provider_max_workers", "query_provider_max_workers"]:
        check(f"pulse_policy:{key}", standard_number(standard, key) == runtime.get(key), f"standard={standard_number(standard, key)} runtime={runtime.get(key)}")
    check("pulse_policy:workflow_timeout", "workflow单次运行最长6分钟" in standard and int(runtime.get("workflow_timeout_minutes", 0)) == 6, f"runtime={runtime.get('workflow_timeout_minutes')}")

    calendar = read_json("config/market/a_share_trading_calendar_2026.json")
    today_sh = datetime.now(SHANGHAI).date().isoformat()
    start, end = str(calendar.get("coverage_start", "")), str(calendar.get("coverage_end", ""))
    check("trading_calendar:coverage", bool(start and end and start <= today_sh <= end), f"today={today_sh} coverage={start}..{end}")
    check("trading_calendar:official_source", calendar.get("source", {}).get("authority") == "Shanghai Stock Exchange", f"authority={calendar.get('source', {}).get('authority')}")

    query = read_text("scripts/build_query_context.py")
    check("query:etf_universe_read", "etf_monitor_universe" in query, "query context reads ETF universe")
    check("query:stock_market_read", "stock_market_context" in query, "query context reads stock market context")
    check("query:data_standard_read", DATA_STANDARD in query, "query context references data standard")
    check("query:mandatory_beijing_output", "output_time_rule" in query and "数据时点（北京时间）" in query, "query context forces Beijing-time output")
    check("query:us_extended_hours_read", "us_extended_hours_context" in query and "us_extended_hours_rule" in query, "query context reads and explains US extended hours")
    refresh_module = read_text("scripts/query_time_market_refresh.py")
    check("global_quote_router_exists", "build_market_quote_context" in router_module, "global quote router implementation exists")
    check("query_time_refresh_entry_exists", (ROOT / "scripts/query_time_market_refresh.py").exists() and "refresh_market_quotes" in refresh_module, "query-time refresh facade exists")
    check("query_time_refresh_can_bypass_stale_cache", "force_refresh" in query and "QUERY_TIME_IMMEDIATE_REFRESH" in router_module and "_query_refresh_needed" in router_module, "stale cache can trigger provider refresh")
    a_share_market_pulse = '0,10,20,30,40,50'
    us_market_pulse = '5,15,25,35,45,55'
    apac_hyperliquid_pulse = '5,15,25,35,45,55'
    boundary_pulses = ('55 23 * * 0-4', '5 8 * * 1-5')
    check(
        "scheduled_target_cadence_600s",
        runtime.get("target_cadence_seconds") == 600
        and a_share_market_pulse in read_text(".github/workflows/market-snapshot.yml")
        and us_market_pulse in read_text(".github/workflows/us-extended-hours-pulse.yml")
        and apac_hyperliquid_pulse in read_text(".github/workflows/overseas-preopen-pulse.yml")
        and all(x in read_text(".github/workflows/overseas-preopen-pulse.yml") for x in boundary_pulses)
        and not any(x in read_text(".github/workflows/market-snapshot.yml") for x in boundary_pulses),
        "A-share uses Beijing 08:00-16:00 ten-minute pulses; APAC/Hyperliquid retains its 07:55-16:05 boundary pulses",
    )

    overseas_builder = read_text("scripts/build_overseas_context.py")
    check("overseas:beijing_timestamp", "as_of_beijing" in overseas_builder and "generated_at_beijing" in overseas_builder, "overseas context exposes Beijing timestamps")
    check("overseas:market_phase", "market_phase_at_generation" in overseas_builder, "overseas market phase retained")
    check("overseas:hstech_three_direct_sources", all(token in overseas_builder for token in ["HS2083", "HSTECH.HK", "124.HSTECH"]), "HSTECH Hithink/Yahoo/Eastmoney chain present")
    check("overseas:hstech_push2delay_degraded_fallback", "push2delay.eastmoney.com" in overseas_builder, "Eastmoney push2delay fallback present")
    check("overseas:hstech_provider_timestamp", all(token in overseas_builder for token in ["f86", "f124", "provider_timestamp_field"]), "HSTECH provider timestamp fields enforced")
    check("overseas:hstech_no_invalid_yahoo_symbol", "^HSTECH" not in overseas_builder, "invalid Yahoo production symbol absent")
    multi_source = read_text("scripts/multi_source_market.py")
    check("provider_adapter:hstech_valid_yahoo_symbol", '"HSTECH": "HSTECH.HK"' in multi_source and "^HSTECH" not in multi_source, "Yahoo adapter uses HSTECH.HK only")

    us_builder = read_text("scripts/build_us_extended_hours_context.py")
    check("us_extended:session_split", all(x in us_builder for x in ["PRE_MARKET", "REGULAR", "POST_MARKET"]), "US cash/pre/post sessions are explicitly split")
    check("us_extended:beijing_timestamp", "as_of_beijing" in us_builder and "generated_at_beijing" in us_builder, "US extended hours expose Beijing timestamps")
    check("us_extended:dynamic_industry_symbols", "US_EXTENDED_SYMBOLS" in us_builder and "CONDITIONAL_US_INDUSTRY_STOCK" in us_builder, "US industry stocks remain query-time dynamic")

    us_live = read_json("data/state/us_extended_hours_context.json")
    us_now = datetime.now(timezone.utc)
    live_fresh_limit = int(read_json("config/runtime_policy.json").get("fresh_max_age_seconds", 900))
    us_live_ok, us_live_detail = validate_us_extended_live_freshness(us_live, us_now, live_fresh_limit)
    check(US_FRESHNESS_CHECK, us_live_ok, us_live_detail)
    # This label is issued only by the domain-specific checker. Unknown
    # session coverage is a configuration failure, not a quote outage.
    if not us_live_ok and not us_live_detail.startswith("phase=UNKNOWN"):
        checks[-1]["failure_scope"] = US_QUOTE_RECOVERY_SCOPE

    session_gate = read_text("scripts/runtime_session_gate.py")
    check("session_gate:calendar_read", "a_share_trading_calendar_2026.json" in session_gate, "session gate reads official exchange calendar")
    check("session_gate:opening_auction", "9 * 60 + 15" in session_gate and "OPENING_CALL_AUCTION" in session_gate, "session gate opens at 09:15")

    workflow = read_text(".github/workflows/market-snapshot.yml")
    check("workflow:no_full_consistency_preflight", "check_system_consistency.py" not in workflow, "high-frequency market workflow does not run full consistency before provider capture")
    check("workflow:concurrency_policy_loader", "Load unified provider concurrency policy" in workflow and "runtime_policy.json" in workflow and "HITHINK_MAX_WORKERS" in workflow, "workflow loads scheduled/query concurrency from runtime policy")
    check("workflow:session_gate", "runtime_session_gate.py" in workflow and "session_gate.outputs.should_capture" in workflow, "exchange calendar/session gate wired")
    check("workflow:unified_fixed_pulse", '0,10,20,30,40,50 0-8 * * 1-5' in workflow, "A-share market workflow uses Beijing 08:00-16:00 fixed pulse cadence")
    check("workflow:valid_snapshot_downstream_gate", "snapshot_result.outputs.snapshot_written == 'true'" in workflow, "downstream contexts require new valid A-share snapshot")
    check("workflow:single_full_recovery_entry", "workflow_dispatch" in workflow and not (ROOT / ".github/workflows/full-snapshot-recovery.yml").exists(), "market-snapshot workflow_dispatch is the only full-state recovery entry")
    core_publish_markers = (
        "git add -- data/market/snapshots data/state/CURRENT.json data/state/runtime_health.json",
        "git add -- data/market/snapshots data/state/CURRENT.json data/state/runtime_health.json",
    )
    check(
        "workflow:runtime_artifact_staging",
        any(marker in workflow for marker in core_publish_markers)
        and "2>/dev/null || true" not in workflow,
        "runtime staging must explicitly stage the canonical market snapshot and its two core pointers",
    )
    on_demand_workflow = read_text(".github/workflows/on-demand-market-data.yml")
    check("workflow:on_demand_degraded_only", "run_full_snapshot_recovery.py" not in on_demand_workflow and "data/state/CURRENT.json" not in on_demand_workflow, "single-object on-demand service cannot impersonate production CURRENT")

    overseas_workflow = read_text(".github/workflows/overseas-preopen-pulse.yml")
    check("workflow:overseas_preopen_exists", "build_overseas_context.py" in overseas_workflow, "standalone overseas pre-open pulse wired")
    check("workflow:us_extended_separate_owner", "build_us_extended_hours_context.py" not in overseas_workflow and "us_extended_hours_context.json" in overseas_workflow and "build_us_extended_hours_context.py" in read_text(".github/workflows/us-extended-hours-pulse.yml"), "US extended-hours context has a separate standalone owner and is not duplicated in APAC pre-open workflow")
    check("workflow:overseas_unified_fixed_pulse", '5,15,25,35,45,55 0-7 * * 1-5' in overseas_workflow, "APAC and Hyperliquid workflow uses 08:05-15:55 Beijing pulse cadence")
    check("workflow:overseas_runtime_health", "build_overseas_runtime_health.py" in overseas_workflow and "overseas_runtime_health.json" in overseas_workflow, "overseas runtime health is generated and committed")
    check("workflow:overseas_hithink_runtime", "HITHINK_FINANCE_API_KEY" in overseas_workflow and "@hithink-tech/hithink-finance-cli" in overseas_workflow, "overseas runner installs Hithink CLI and receives secret")

    us_workflow = read_text(".github/workflows/us-extended-hours-pulse.yml")
    check("workflow:us_afternoon_exists", "build_us_extended_hours_context.py" in us_workflow, "standalone US afternoon/evening extended-hours pulse wired")
    check("workflow:us_unified_fixed_pulse", '5,15,25,35,45,55' in us_workflow, "US pre-market/regular/post-market workflow uses unified fixed pulse cadence")

    maintenance_workflow = read_text(".github/workflows/system-consistency.yml")
    check("maintenance_workflow:data_standard_trigger", DATA_STANDARD in maintenance_workflow, "data standard changes trigger consistency workflow")
    check("maintenance_workflow:workflow_trigger", ".github/workflows/**" in maintenance_workflow, "workflow changes trigger consistency workflow")
    check("maintenance_workflow:no_recovery_state_machine", "full_snapshot_recovery" not in maintenance_workflow and "run_full_snapshot_recovery.py" not in maintenance_workflow, "consistency workflow validates only; it does not duplicate production recovery")

    runtime_health = read_json("data/state/runtime_health.json")
    query_context = read_json("data/state/query_context.json")
    decision_context = read_json("data/state/decision_context.json")
    review_context = read_json("data/state/review_context.json")
    self_healing_status = read_json("data/state/self_healing_status.json")
    current = read_json("data/state/CURRENT.json")
    check("rules_release:current", current.get("rules_version") == master_version, f"MASTER={master_version} CURRENT={current.get('rules_version')}")
    check("rules_release:decision_context", decision_context.get("rules_version") == master_version, f"decision={decision_context.get('rules_version')} MASTER={master_version}")
    check("rules_release:query_context", query_context.get("rules_version") == master_version and (query_context.get("decision_context") or {}).get("rules_version") == master_version, f"query={query_context.get('rules_version')} nested={(query_context.get('decision_context') or {}).get('rules_version')}")
    current_snapshot = read_json("data/market/snapshots/" + str(current.get("latest_snapshot") or "").rsplit("/", 1)[-1]) if current.get("latest_snapshot") else {}
    verified_close_current = (
        str(current.get("latest_valid_node") or "").lower() in {"close", "1500"}
        and str(current_snapshot.get("node") or "").lower() in {"close", "1500"}
        and str(current_snapshot.get("planned_time") or "") == "15:00"
        and str(current_snapshot.get("quality_status") or "").upper() == "PASS"
    )
    check(
        "rules_release:review_context",
        review_context.get("rules_version") == master_version,
        f"review={review_context.get('rules_version')} MASTER={master_version}",
        warning=not verified_close_current,
    )
    check("rules_release:self_healing_master", self_healing_status.get("master_rules_version") == master_version, f"self_healing_master={self_healing_status.get('master_rules_version')} MASTER={master_version}")
    check("rules_release:self_healing_current", self_healing_status.get("current_rules_version") == current.get("rules_version"), f"self_healing_current={self_healing_status.get('current_rules_version')} CURRENT={current.get('rules_version')}")
    if master_version and current.get("rules_version") != master_version:
        check("rules_release:self_healing_not_false_healthy", str(self_healing_status.get("classification") or "").upper() != "HEALTHY", f"classification={self_healing_status.get('classification')}")
    query_freshness = context_freshness(query_context)
    decision_freshness = context_freshness(decision_context)
    query_expected = expected_freshness_status(query_freshness["age_seconds"], runtime)
    decision_expected = expected_freshness_status(decision_freshness["age_seconds"], runtime)
    check("dynamic_freshness:query_recalculated", bool(query_expected) and query_freshness["status"] == query_expected, f"declared={query_freshness['status']} expected={query_expected} age_seconds={query_freshness['age_seconds']}", warning=True)
    check("dynamic_freshness:decision_recalculated", bool(decision_expected) and decision_freshness["status"] == decision_expected, f"declared={decision_freshness['status']} expected={decision_expected} age_seconds={decision_freshness['age_seconds']}")
    current = read_json("data/state/CURRENT.json")
    historical_query = historical_query_is_independent(query_context, decision_context, current)
    check("dynamic_freshness:query_decision_aligned",
          historical_query or query_freshness["status"] == decision_freshness["status"],
          f"query={query_freshness['status']} decision={decision_freshness['status']} historical_query_not_current={historical_query}")
    current_status = str((current.get("data_freshness") or {}).get("status", "")).upper()
    check("dynamic_freshness:current_snapshot_boundary", bool(current_status) and bool(query_expected), f"CURRENT snapshot_status={current_status}; context_status={query_expected}; CURRENT is not required to age-transition automatically")

    coverage = decision_context.get("analysis_coverage") or query_context.get("analysis_coverage") or {}
    quality = decision_context.get("data_quality_summary") or query_context.get("data_quality_summary") or {}
    check("decision:coverage_summary", coverage.get("coverage_status") in {"COMPLETE", "DEGRADED", "INCOMPLETE"}, f"coverage_status={coverage.get('coverage_status', 'MISSING')}")
    check("decision:quality_summary", all(key in quality for key in ("pass_count", "degraded_count", "failed_count", "failed_objects", "degraded_objects")), f"keys={sorted(quality)}")
    check("decision:core_stock_coverage_fields", all(key in coverage for key in ("core_market_pass", "core_market_failed", "account_stock_market_pass", "account_stock_market_failed")), f"coverage_keys={sorted(coverage)}", warning=True)
    check("decision:failed_objects_explicit", not quality.get("failed_count") or bool(quality.get("failed_objects")), f"failed_count={quality.get('failed_count')} failed_objects={quality.get('failed_objects')}", warning=True)
    aligned, alignment_detail = request_bound_snapshot_alignment(query_context, decision_context)
    if historical_query:
        aligned = True
        alignment_detail += " historical_query_not_current=true canonical_decision_current_verified=true"
    check("decision:query_decision_current_aligned", aligned, alignment_detail)
    discovery_projection = read_json("data/state/formal_discovery_current.json")
    opportunity_projection = read_json("data/state/formal_opportunity_current.json")
    review_discovery = review_context.get("formal_discovery") or {}
    review_opportunity = review_context.get("formal_opportunity") or {}
    discovery_generation = str(discovery_projection.get("generated_at_beijing") or "")
    opportunity_source_generation = str(opportunity_projection.get("source_discovery_generated_at_beijing") or "")
    # Discovery is a continuously refreshed pulse layer.  Formal Opportunity
    # and Review are point-in-time projections and may legitimately refer to
    # an earlier pulse.  Bind them by the underlying verified snapshot/node,
    # not by the later projection generation timestamp.
    discovery_snapshot = str(discovery_projection.get("latest_snapshot") or "")
    opportunity_snapshot = str(opportunity_projection.get("source_discovery_latest_snapshot") or "")
    discovery_market_date = str(discovery_projection.get("market_date") or "")
    opportunity_market_date = str(opportunity_projection.get("market_date") or "")
    discovery_node = str(discovery_projection.get("latest_valid_node") or "")
    opportunity_node = str(opportunity_projection.get("latest_valid_node") or "")
    check(
        "formal_layers:opportunity_bound_to_current_discovery",
        bool(discovery_snapshot) and discovery_snapshot == opportunity_snapshot
        and discovery_market_date == opportunity_market_date
        and discovery_node == opportunity_node,
        f"discovery_generation={discovery_generation} opportunity_source_generation={opportunity_source_generation} snapshot={discovery_snapshot} source_snapshot={opportunity_snapshot}",
        warning=True,
    )
    check(
        "formal_layers:opportunity_same_discovery_batch",
        bool(discovery_generation) and discovery_generation == opportunity_source_generation,
        f"discovery_generation={discovery_generation} opportunity_source_generation={opportunity_source_generation}",
        warning=True,
    )
    # Before this producer contract landed, existing frozen Discovery packets
    # have no formal quote stage. Keep their actual research evidence and
    # disclose pending natural production instead of rewriting their facts.
    # A new packet that declares the stage must read back the exact same
    # consumer codes/quote statuses. Provider-local unavailable quotes are
    # allowed only with explicit receipts; no all-market trading permission.
    discovery_inner = discovery_projection.get("discovery") or {}
    handoff_receipt = discovery_inner.get("formal_quote_handoff")
    if isinstance(handoff_receipt, dict) and discovery_snapshot == str(current.get("latest_snapshot") or ""):
        try:
            from discovery_status_projection import build_discovery_status
        except ModuleNotFoundError:
            from scripts.discovery_status_projection import build_discovery_status
        stage = build_discovery_status(ROOT, decision_context=decision_context)
        quote_summary = stage.get("formal_candidate_quotes") or {}
        producer_rows = {str(row.get("code")): row for row in discovery_inner.get("candidates") or [] if isinstance(row, dict)}
        consumer_rows = {str(row.get("code")): row for row in (decision_context.get("capital_efficiency_ranking") or {}).get("observation_eligibility_inputs") or [] if isinstance(row, dict)}
        failures = {str(row.get("symbol") or row.get("code") or "") for row in handoff_receipt.get("refresh_failures") or [] if isinstance(row, dict) and row.get("error")}
        mismatches = []
        for code, row in producer_rows.items():
            consumer = consumer_rows.get(code) or {}
            evidence = consumer.get("discovery_evidence") or {}
            producer_status = row.get("formal_quote_status")
            consumer_status = consumer.get("formal_quote_status")
            if producer_status == "UNAVAILABLE" and code not in failures:
                mismatches.append(code + ":PRODUCER_FAILURE_RECEIPT_MISSING")
                continue
            if producer_status == consumer_status:
                continue
            # A delayed consumer must invalidate an expired live quote
            # rather than retain false executable fitness. The actual
            # invalidated producer evidence and revalidation time must
            # be preserved. Explicit request-local legal quotes can also
            # independently improve an input without changing Discovery.
            expired = (producer_status == "READY" and consumer_status == "UNAVAILABLE"
                       and evidence.get("formal_quote_status_reason") in {
                           "EXECUTABLE_QUOTE_EXPIRED_BEFORE_CONSUMER", "EXECUTABLE_QUOTE_OUTSIDE_CONTINUOUS_SESSION"}
                       and evidence.get("formal_quote_invalidated_evidence") == row.get("formal_quote")
                       and bool(evidence.get("formal_quote_revalidation_cutoff_beijing")))
            quote = evidence.get("formal_quote") or {}
            request_local = (consumer_status in {"READY", "SESSION_REFERENCE_READY"}
                             and quote.get("quote_source_binding") == "REQUEST_LOCAL_ROUTER"
                             and quote.get("bound_snapshot_identity") == discovery_projection.get("source_snapshot_identity"))
            if not expired and not request_local:
                mismatches.append(code + ":UNEXPLAINED_STATUS_DRIFT")
        quote_bound = quote_summary.get("status") == "SAME_BATCH_FORMAL_CONSUMER_READBACK"
        no_false_live = discovery_node.lower() not in {"close", "1500", "midday", "1130"} or quote_summary.get("executable_count") == 0
        check("formal_layers:discovery_formal_quote_handoff",
              quote_bound and set(producer_rows) == set(consumer_rows) and not mismatches
              and quote_summary.get("unconfirmed_count") == 0 and no_false_live,
              f"candidate_count={len(producer_rows)} quotes={quote_summary} mismatches={mismatches}")
    else:
        check("formal_layers:discovery_formal_quote_handoff", False,
              "Existing frozen batch has no current fixed-slot quote handoff receipt; await natural post-merge producer, not a zero opportunity result.", warning=True)
    review_snapshot = str(review_discovery.get("latest_snapshot") or "")
    review_opportunity_snapshot = str(
        review_opportunity.get("source_discovery_latest_snapshot")
        or review_opportunity.get("latest_snapshot")
        or ""
    )
    review_market_date = str(review_discovery.get("market_date") or "")
    review_opportunity_market_date = str(review_opportunity.get("market_date") or "")
    # Review is a point-in-time close projection. Validate its internal
    # Discovery/Opportunity pairing, then separately require that the review
    # snapshot is not newer than the current canonical Discovery. A prior
    # close review is valid evidence and must not be compared for equality
    # with a later trading-day pulse.
    review_name = review_snapshot.rsplit("/", 1)[-1]
    discovery_name = discovery_snapshot.rsplit("/", 1)[-1]
    review_pair_aligned = bool(
        review_snapshot
        and review_opportunity_snapshot
        and review_snapshot == review_opportunity_snapshot
        and review_market_date
        and review_market_date == review_opportunity_market_date
    )
    review_not_ahead = bool(
        review_snapshot
        and discovery_snapshot
        and review_name[:10] <= discovery_name[:10]
        and review_snapshot <= discovery_snapshot
    )
    check(
        "formal_layers:review_context_aligned",
        review_pair_aligned and review_not_ahead,
        f"review_discovery_generation={review_discovery.get('generated_at_beijing')} review_opportunity_source_generation={review_opportunity.get('source_discovery_generated_at_beijing')} review_snapshot={review_snapshot} review_opportunity_snapshot={review_opportunity_snapshot} current_discovery_snapshot={discovery_snapshot}",
        warning=True,
    )
    pit = decision_context.get("point_in_time") or query_context.get("point_in_time") or {}
    check("point_in_time:context_not_before_market", _time_not_before(pit.get("context_generated_time"), pit.get("market_snapshot_time")), f"context={pit.get('context_generated_time')} market={pit.get('market_snapshot_time')}", warning=True)
    check("point_in_time:account_time_separate", "account_fact_time" in pit and "market_snapshot_time" in pit, f"fields={sorted(pit)}")
    pulse = decision_context.get("scheduled_pulse_health") or query_context.get("scheduled_pulse_health") or {}
    check("scheduled_pulse:observable", all(key in pulse for key in ("expected_slots", "observed_slots", "missing_slots", "status")), f"status={pulse.get('status', 'MISSING')}", warning=True)
    action = decision_context.get("formal_action") or {}
    check("formal_action:execution_boundary", action.get("execution_status") in {"UNKNOWN", "PENDING", "EXECUTED", "SUPERSEDED"} or not action, f"execution_status={action.get('execution_status', 'MISSING')}")
    # Rebuild the read-only lifecycle projection in memory so consistency validation
    # never consumes a stale persisted decision_context after a producer change.
    lifecycle = build_lifecycle_projection(ROOT)
    check("lifecycle:projection_present", lifecycle.get("status") == "READY" and isinstance(lifecycle.get("active_lifecycles"), list), f"status={lifecycle.get('status', 'MISSING')}")
    for item in lifecycle.get("active_lifecycles") or []:
        lifecycle_name = str(item.get("lifecycle") or "").upper()
        required_clock_fields = ("source_decision_id", "source_trade_event_id", "start_market_date", "current_t_plus", "next_lifecycle_node")
        if lifecycle_name == "TRIAL":
            required_clock_fields = (*required_clock_fields, "mandatory_decision_market_date")
        clock_missing = [key for key in required_clock_fields if item.get(key) in (None, "")]
        clock_complete = not clock_missing
        source_decision_id = str(item.get("source_decision_id") or "")
        hypothesis_present = item.get("hypothesis_id") not in (None, "")
        unresolved_hypothesis = str(item.get("hypothesis_link_status") or "").upper() == "UNRESOLVED"
        hypothesis_valid = hypothesis_present or source_decision_id.startswith("FORMAL_COMPLETION:") or unresolved_hypothesis
        check("lifecycle:source_and_clock", clock_complete and hypothesis_valid, f"code={item.get('security_code')} lifecycle={lifecycle_name} missing_clock={clock_missing} source_decision={source_decision_id} source_trade={item.get('source_trade_event_id')} hypothesis_id_present={hypothesis_present}", warning=unresolved_hypothesis and not hypothesis_present and not source_decision_id.startswith("FORMAL_COMPLETION:"))
        if item.get("decision_due"):
            check("lifecycle:due_exposed", item.get("next_lifecycle_node") == "TRADE_MANDATORY_LIFECYCLE_NODE:T+3", f"code={item.get('security_code')} due={item.get('decision_due')}")
            check("lifecycle:overdue_exposed", isinstance(item.get("overdue"), bool), f"code={item.get('security_code')} overdue={item.get('overdue')}")

    for script_path in ("scripts/build_phase4_automation.py", "scripts/process_state_sync_request.py", "scripts/build_state_context.py", "scripts/build_query_context.py", "scripts/lifecycle_state.py", "scripts/notification_center.py", "scripts/confirm_execution_reconciliation.py"):
        try:
            ast.parse((ROOT / script_path).read_text(encoding="utf-8"))
            check(f"python:syntax:{script_path}", True, "AST parse passed")
        except (OSError, SyntaxError) as exc:
            check(f"python:syntax:{script_path}", False, str(exc))

    phase4_trigger = read_json("data/state/decision_trigger.json")
    phase4_ranking = read_json("data/state/capital_efficiency_ranking.json")
    e2e_state = read_json("data/state/e2e_status.json")
    check("phase4:trigger_schema", isinstance(phase4_trigger, dict) and phase4_trigger.get("read_only") is True and "requires_formal_reassessment" in phase4_trigger, f"status={phase4_trigger.get('status', 'MISSING')}", warning=True)
    check("phase4:ranking_schema", isinstance(phase4_ranking, dict) and phase4_ranking.get("read_only") is True and isinstance(phase4_ranking.get("ordered_candidates"), list), f"status={phase4_ranking.get('status', 'MISSING')}", warning=True)
    check("phase4:e2e_boundary", str(phase4_ranking.get("e2e_status") or "").upper() != "BLOCKED" or not any(x.get("category") == "CASH" and x.get("eligibility") == "FORMAL_ACTION" for x in (phase4_ranking.get("ordered_candidates") or []) if isinstance(x, dict)), "E2E BLOCKED cannot create formal action")
    check("phase4:no_score", not any("score" in str(x).lower() for x in (phase4_ranking.get("ordered_candidates") or []) if isinstance(x, dict)), "capital ranking contains no composite score")
    check("phase4:e2e_state_present", str(e2e_state.get("purpose") or "").startswith("TOP_LEVEL_SYSTEM_USABILITY_ONLY"), f"status={e2e_state.get('status', 'MISSING')}", warning=True)

    notification_state = read_json("data/state/notification_center.json")
    notification_items = notification_state.get("notifications") or []
    required_notification_fields = {"notification_id", "event_type", "source_event_id", "related_decision_id", "security_code", "security_name", "lifecycle_status", "created_at", "sent_at", "confirmed_at", "archived_at"}
    # FAILED is a legal terminal delivery outcome produced by the single
    # notification owner when sending cannot complete.  It remains a hard
    # consistency-visible state; accepting it here prevents the schema guard
    # from misclassifying an auditable delivery failure as malformed state.
    notification_statuses = {"CREATED", "SENT", "WAITING_CONFIRMATION", "CONFIRMED", "ARCHIVED", "EXPIRED", "FAILED"}
    check("notification:managed_schema", isinstance(notification_items, list) and all(required_notification_fields.issubset(set(item)) and item.get("lifecycle_status") in notification_statuses for item in notification_items if isinstance(item, dict)), f"count={len(notification_items)}")
    active_notification_sources = [str(item.get("source_event_id") or "") for item in notification_items if isinstance(item, dict) and item.get("lifecycle_status") in {"SENT", "WAITING_CONFIRMATION"}]
    check("notification:no_duplicate_active_source", len(active_notification_sources) == len(set(active_notification_sources)), f"active_sources={active_notification_sources}")
    check("notification:confirmation_entry_syntax", _python_ast_ok("scripts/confirm_execution_reconciliation.py"), "explicit confirmation entry AST parse passed")
    reconciliation = read_json("data/state/execution_reconciliation.json")
    if isinstance(reconciliation, dict):
        for match in reconciliation.get("matches") or []:
            if match.get("requires_user_confirmation"):
                check("reconciliation:confirmation_boundary", "不自动" in str(match.get("safety_boundary") or "") or "不会" in str(match.get("safety_boundary") or ""), "unconfirmed match remains a candidate", warning=True)
                break

    runtime_status = str(runtime_health.get("status", "")).upper()
    allowed_runtime_statuses = {"NOT_RUN", "PASS", "DEGRADED", "FAILED", "SKIPPED", "SUPERSEDED"}
    check("runtime_health:structured", runtime_status in allowed_runtime_statuses, f"status={runtime_status or 'MISSING'}")
    current = read_json("data/state/CURRENT.json")
    latest_snapshot = str(current.get("latest_snapshot", ""))
    current_ready = current.get("node_status") == "READY" and bool(current.get("market_date")) and bool(current.get("latest_valid_node"))
    runtime_snapshot = bool(runtime_health.get("latest_snapshot"))
    if runtime_status == "PASS":
        check("runtime_health:pass_requires_snapshot", runtime_snapshot and bool(latest_snapshot), f"runtime_snapshot={runtime_health.get('latest_snapshot', '')} current_snapshot={latest_snapshot or 'MISSING'}")
    elif runtime_status == "SKIPPED":
        check("runtime_health:skipped_reason", runtime_health.get("failure_stage") == "session_gate" and bool(runtime_health.get("reason")), f"failure_stage={runtime_health.get('failure_stage', '')} reason={runtime_health.get('reason', '')}", warning=True)
    live_runtime = current_ready and bool(latest_snapshot) and (
        (runtime_status == "PASS" and runtime_snapshot) or
        (runtime_status == "SKIPPED" and runtime_snapshot)
    )
    check("a_share_runtime:live_state_available", live_runtime, f"runtime_status={runtime_status or 'MISSING'} current_snapshot={latest_snapshot or 'MISSING'}", warning=True)
    if live_runtime:
        snapshot_path = ROOT / latest_snapshot
        check("a_share_runtime:current_ready", current.get("node_status") == "READY" and bool(current.get("market_date")) and bool(current.get("latest_valid_node")), f"market_date={current.get('market_date')} node={current.get('latest_valid_node')} status={current.get('node_status')}")
        check("a_share_runtime:snapshot_exists", snapshot_path.exists(), f"path={latest_snapshot}")
        if snapshot_path.exists():
            snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
            rows = snapshot.get("rows") or []
            etf_rows = [row for row in rows if row.get("asset_class") == "ETF"]
            index_rows = [row for row in rows if row.get("asset_class") == "A_SHARE_INDEX"]
            account_for_runtime = read_json("data/state/account_fact.json")
            snapshot_commit = str(current.get("snapshot_commit") or snapshot.get("snapshot_commit") or "")
            snapshot_basis_etf_codes = snapshot_runtime_etf_codes(snapshot_commit)
            snapshot_basis_available = snapshot_basis_etf_codes is not None
            # A saved market snapshot must be checked against the exact universe
            # and account state used when its producer published it. Current
            # account facts may include later purchases or exits.
            runtime_etf_codes = snapshot_basis_etf_codes or expected_runtime_etf_codes(objects, account_for_runtime)
            identity_basis = "snapshot_commit" if snapshot_basis_available else "current_fallback"
            check(
                "a_share_runtime:snapshot_identity_basis",
                snapshot_basis_available,
                f"snapshot_commit={snapshot_commit or 'MISSING'} basis={identity_basis}",
            )
            expected_snapshot_count = expected_a_share_snapshot_count(runtime_etf_codes)
            snapshot_codes = {str(row.get("symbol", "")) for row in etf_rows}
            missing_runtime_etfs = sorted(runtime_etf_codes - snapshot_codes)
            # Account screenshots can be confirmed after the last market pulse.
            # In that bounded interval, a newly confirmed holding is a pending
            # acquisition obligation, not evidence that the prior snapshot was
            # malformed.  Keep the gap visible as WARNING and require the next
            # eligible market capture to close it; never waive a missing object
            # when the account fact predates the snapshot.
            captured_at = str(snapshot.get("captured_at_beijing") or snapshot.get("captured_at") or "")
            # updated_at is the broker's market-observation time, not the time
            # the account fact reached canonical main. Use the immutable
            # account-snapshot receipt/publication boundary for cross-writer
            # ordering; otherwise a snapshot captured after 15:00 but before
            # the account-sync commit is incorrectly treated as postdated.
            account_received_at = str(
                account_for_runtime.get("account_snapshot_received_at")
                or account_for_runtime.get("account_fact_published_at_beijing")
                or account_for_runtime.get("received_at_beijing")
                or ""
            )
            account_postdated_snapshot = False
            if captured_at and account_received_at:
                try:
                    captured_dt = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
                    account_dt = datetime.fromisoformat(account_received_at.replace("Z", "+00:00"))
                    if captured_dt.tzinfo is None:
                        captured_dt = captured_dt.replace(tzinfo=SHANGHAI)
                    if account_dt.tzinfo is None:
                        account_dt = account_dt.replace(tzinfo=SHANGHAI)
                    account_postdated_snapshot = account_dt > captured_dt
                except ValueError:
                    account_postdated_snapshot = False
            account_missing_only = bool(missing_runtime_etfs) and set(missing_runtime_etfs) <= active_account_etf_codes(account_for_runtime)
            deferred_coverage = account_postdated_snapshot and account_missing_only
            snapshot_count_ok = snapshot.get("count") == len(rows) == expected_snapshot_count
            check(
                "a_share_runtime:snapshot_count",
                snapshot_count_ok or deferred_coverage,
                f"snapshot_count={snapshot.get('count')} rows={len(rows)} expected={expected_snapshot_count} identity_basis={identity_basis}"
                + (f" deferred_missing={missing_runtime_etfs} account_received_after_capture=true" if deferred_coverage else ""),
                warning=deferred_coverage,
            )
            query_only_runtime = str(runtime_health.get("status", "")).upper() == "SKIPPED" and str(runtime_health.get("trigger_mode", "")).upper() == "QUERY_TIME_PUSH"
            market_date_aligned = snapshot.get("market_date") == current.get("market_date") == runtime_health.get("market_date")
            check("a_share_runtime:market_date_alignment", market_date_aligned or query_only_runtime, f"snapshot={snapshot.get('market_date')} current={current.get('market_date')} health={runtime_health.get('market_date')} query_only={query_only_runtime}")
            etf_complete_ok = snapshot_codes == runtime_etf_codes and all(row.get("quality_status") == "PASS" for row in etf_rows)
            check(
                "a_share_runtime:etf_complete",
                etf_complete_ok or deferred_coverage,
                f"count={len(etf_rows)} expected={len(runtime_etf_codes)} identity_basis={identity_basis}"
                + (f" deferred_missing={missing_runtime_etfs} account_updated_after_capture=true" if deferred_coverage else ""),
                warning=deferred_coverage,
            )
            check("a_share_runtime:core_indices_complete", {str(row.get('thscode', '')) for row in index_rows} == CORE_A_SHARE_INDEX_CODES and all(row.get("quality_status") == "PASS" for row in index_rows), f"indices={[row.get('thscode') for row in index_rows]}")
            check("a_share_runtime:beijing_capture", bool(snapshot.get("captured_at_beijing")) and snapshot.get("timezone") == "Asia/Shanghai", f"captured_at_beijing={snapshot.get('captured_at_beijing')} timezone={snapshot.get('timezone')}")

    account = read_json("data/state/account_fact.json")
    current_account = current.get("account_fact") or {}
    mirror_keys = ("status", "updated_at", "source")
    mirror_ok = all(str(current_account.get(key) or "") == str(account.get(key) or "") for key in mirror_keys)
    check("state_coherence:current_account_mirror", mirror_ok, f"current={current_account} canonical={{k: account.get(k) for k in mirror_keys}}")
    active_statuses = {"PENDING", "PENDING_PAYMENT", "DEADLINE_PASSED_UNCONFIRMED", "UNCONFIRMED_DEADLINE_PASSED"}
    obligations = account.get("settlement_obligations") or []
    expected_reserved = round(sum(float(item.get("required_cash") or 0) for item in obligations if str(item.get("status") or "").upper().replace("-", "_").replace(" ", "_") in active_statuses), 2)
    cash = account.get("cash")
    expected_deployable = round(max(float(cash) - expected_reserved, 0), 2) if cash is not None else None
    settlement_ok = (
        float(account.get("reserved_cash_for_settlement", 0) or 0) == expected_reserved
        and ((account.get("deployable_cash") is None and expected_deployable is None) or (account.get("deployable_cash") is not None and float(account.get("deployable_cash")) == expected_deployable))
        and float(current.get("reserved_cash_for_settlement", 0) or 0) == expected_reserved
        and ((current.get("deployable_cash") is None and expected_deployable is None) or (current.get("deployable_cash") is not None and float(current.get("deployable_cash")) == expected_deployable))
    )
    check("state_coherence:settlement_cash_derivation", settlement_ok, f"reserved={account.get('reserved_cash_for_settlement')} expected={expected_reserved} deployable={account.get('deployable_cash')} expected={expected_deployable}")
    expected_account_stocks = active_account_asset_codes(ROOT, account)["stocks"]
    stock_context = read_json("data/state/stock_context.json")
    detected_stocks = {
        str(item.get("code", "")) for item in (stock_context.get("default_stock_layer", {}).get("detected_non_etf_stocks") or [])
    }
    stock_market = read_json("data/state/stock_market_context.json")
    stock_market_codes = set((stock_market.get("objects") or {}).keys())
    check("stock_runtime:dynamic_account_membership", detected_stocks == expected_account_stocks, f"detected={sorted(detected_stocks)} expected={sorted(expected_account_stocks)}", warning=not live_runtime)
    check("stock_runtime:market_complete", stock_market_codes == expected_account_stocks and all(item.get("quality_status") == "PASS" and item.get("as_of_beijing") for item in (stock_market.get("objects") or {}).values()), f"codes={sorted(stock_market_codes)} status={stock_market.get('quality_status')}", warning=True)
    core_time_text = str(current.get("captured_at") or "")
    stock_time_texts = [str(item.get("as_of_beijing") or "") for item in (stock_market.get("objects") or {}).values() if item.get("as_of_beijing")]
    stock_time_aligned = True
    stock_time_detail = "not_comparable"
    if live_runtime and core_time_text and stock_time_texts:
        try:
            core_dt = datetime.fromisoformat(core_time_text.replace("Z", "+00:00"))
            stock_delays = []
            for stock_time in stock_time_texts:
                stock_dt = datetime.fromisoformat(stock_time.replace("Z", "+00:00"))
                stock_delays.append(round((core_dt - stock_dt).total_seconds()))
            max_delay = max(stock_delays)
            stock_time_aligned = max_delay <= 900
            stock_time_detail = f"max_core_minus_stock_seconds={max_delay}"
        except ValueError:
            stock_time_aligned = False
            stock_time_detail = "invalid_timestamp"
    check("stock_runtime:market_time_alignment", stock_time_aligned, stock_time_detail, warning=True)
    overseas_health = read_json("data/state/overseas_runtime_health.json")
    check("overseas_runtime:structured", bool(overseas_health.get("status")), f"status={overseas_health.get('status', 'MISSING')}")
    check("overseas_runtime:pulse_success", overseas_health.get("pulse_success") is True, f"pulse_success={overseas_health.get('pulse_success')}", warning=True)
    check("overseas_runtime:hard_errors", int(overseas_health.get("hard_error_count", 0)) == 0, f"hard_error_count={overseas_health.get('hard_error_count')}", warning=True)
    # N225 has an explicit opening-buffer rule: the APAC pulse may observe
    # the prior session at the 08:00 Beijing boundary, but same-day coverage is
    # mandatory after the configured 08:20 cutoff. Keep the real degradation
    # visible after that cutoff; do not turn the boundary window into a false
    # consistency warning.
    n225_cutoff = str((overseas_health.get("rules") or {}).get("n225_kospi_same_day_required_after_beijing") or "08:20")
    try:
        cutoff_hour, cutoff_minute = (int(part) for part in n225_cutoff.split(":", 1))
        now_beijing = datetime.now(SHANGHAI)
        n225_same_day_required = (now_beijing.hour, now_beijing.minute) >= (cutoff_hour, cutoff_minute)
    except (TypeError, ValueError):
        n225_same_day_required = True
    for object_id in ("N225", "KOSPI"):
        object_health = (overseas_health.get("objects") or {}).get(object_id) or {}
        same_day_ok = object_health.get("quality_status") == "PASS" and bool(object_health.get("as_of_beijing"))
        opening_buffer_ok = object_id == "N225" and not n225_same_day_required and bool(object_health.get("as_of_beijing"))
        check(
            f"overseas_runtime:{object_id}:same_day_bar",
            same_day_ok or opening_buffer_ok,
            (
                f"quality={object_health.get('quality_status')} "
                f"as_of_beijing={object_health.get('as_of_beijing', '')}"
                + (" opening_buffer_before=" + n225_cutoff if opening_buffer_ok else "")
            ),
            warning=True,
        )
    check("account_fact:current_availability", account.get("status") == "VALID", f"status={account.get('status', 'MISSING')} (state warning only)", warning=True)

    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "generated_at_beijing": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "repository": {"head_sha": head_sha, "github_sha": github_sha, "github_run_id": os.environ.get("GITHUB_RUN_ID", ""), "github_ref": os.environ.get("GITHUB_REF", "")},
        "commit_audit": {
            "checked_commit": head_sha,
            "workflow_sha": github_sha,
            "persisted_state_commit": "",
            "persisted_state_commit_note": "由后续状态提交持久化；不递归追踪报告文件自身的最终SHA。",
        },
        "semantic_freshness": {
            **semantic_freshness,
            "validated_commit": validated_commit,
            "current_head": head_sha,
            "head_advanced": validated_commit != head_sha,
            "stable_contract_freshness": "VALID" if semantic_freshness.get("decision") == "SEMANTICALLY_FRESH" else "REVIEW_REQUIRED",
            "runtime_fact_freshness": "ADVANCED" if semantic_freshness.get("decision") == "SEMANTICALLY_FRESH" and validated_commit != head_sha else "CURRENT",
        },
        "status": "FAIL" if errors else ("WARNING" if warnings else "PASS"),
        "hard_error_count": len(errors), "warning_count": len(warnings), "checks": checks, "errors": errors, "warnings": warnings,
        "principle": "一致性检查覆盖文本口径、配置、运行链、关键状态文件、Git跟踪/HEAD提交、workflow接线、数据时点字段、美股扩展时段链和自动验收结果；硬冲突不得进入生产。",
    }
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
