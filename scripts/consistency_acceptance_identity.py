"""Coalesce only verified close publications; preserve independent full checks otherwise."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys

try:
    from .close_consistency_handoff import close_identity
except ImportError:
    from close_consistency_handoff import close_identity

ROOT = Path(os.environ.get("ETF_SYSTEM_ROOT", Path(__file__).resolve().parents[1]))

# The market producer owns these inputs. A patch touching anything outside
# the explicit source/support set (especially MASTER, account, requests or
# other producers) keeps its original independent push acceptance.
DISCOVERY_PRODUCER_FILES = {
    "scripts/formal_etf_opportunity_discovery.py",
    "scripts/build_weekly_discovery.py",
    "scripts/discovery_history_maintenance.py",
    "scripts/pulse_history.py",
}
DISCOVERY_SUPPORT_FILES = {
    ".github/workflows/market-snapshot.yml",
    ".github/workflows/system-consistency.yml",
    ".github/workflows/ordinary-pr-ci.yml",
    "scripts/close_consistency_handoff.py",
    "scripts/consistency_acceptance_identity.py",
    "ETF与市场监测数据接口使用规范.md",
    "tests/test_market_runtime_recovery_consistency_gate.py",
    "tests/test_consistency_acceptance_identity.py",
}
PRODUCER_SUBJECTS = {
    "data: publish complete A-share snapshot batch",
    "ops: repair stale A-share derived projections",
}
# This guard prevents a generic or bound report for an earlier code/account/
# snapshot/decision batch from overwriting the canonical report after a race.
# Cross-market pulse/notification receipts may advance independently; the
# exact audit inputs separately bind the US overlay used by the validator.
STABLE_PATHS = (
    "scripts", ".github/workflows", "config", "docs", "tests",
    "ETF规则_MASTER.md", "ETF_SYSTEM_INDEX.md", "ETF与市场监测数据接口使用规范.md",
)
BATCH_PATHS = (
    "data/state/CURRENT.json", "data/state/account_fact.json",
    "data/state/query_context.json", "data/state/decision_context.json",
    "data/state/review_context.json", "data/state/formal_discovery_current.json",
    "data/state/formal_opportunity_current.json",
    "data/state/trade_fact_correction_receipt.json", "data/state/fixed_ratio_position_metrics.json",
    "data/state/execution_quality.json", "data/state/execution_reconciliation.json",
    "events/trades", "events/decisions", "events/reviews", "events/events.jsonl",
    "requests/live_snapshot", "requests/trade_fact_correction",
    "data/state/asset_roles.json", "data/state/capital_efficiency_ranking.json",
    "data/state/etf_strategy_equity.json",
    "ETF当前状态_DASHBOARD.md", "ETF市场行情档案_2026.md", "ETF交易复盘与经验库_2026.md",
)
US_OVERLAYS = (
    "data/state/us_extended_hours_context.json",
    "data/state/us_pulse_runtime_health.json",
)


def git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=root, stderr=subprocess.PIPE)


def git_text(root: Path, *args: str) -> str:
    return git(root, *args).decode("utf-8").strip()


def ancestor(root: Path, first: str, second: str) -> bool:
    return subprocess.run(
        ["git", "merge-base", "--is-ancestor", first, second],
        cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def read_commit(root: Path, commit: str, path: str) -> bytes:
    return git(root, "show", f"{commit}:{path}")


def current(root: Path, commit: str) -> dict:
    return json.loads(read_commit(root, commit, "data/state/CURRENT.json"))


def digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def tree_digest(root: Path, commit: str, paths: tuple[str, ...]) -> str:
    return digest(git(root, "ls-tree", "-r", "-z", commit, "--", *paths))


def batch_guard(root: Path, commit: str) -> dict:
    try:
        snapshot = current(root, commit).get("latest_snapshot")
    except (OSError, ValueError, AttributeError, TypeError, subprocess.SubprocessError):
        snapshot = ""
    if not isinstance(snapshot, str) or not snapshot.startswith("data/market/snapshots/"):
        snapshot = ""
    return {
        "code_digest": tree_digest(root, commit, STABLE_PATHS),
        "batch_digest": tree_digest(root, commit, BATCH_PATHS + ((snapshot,) if snapshot else ())),
        "snapshot": snapshot,
    }


def discovery_only_change(paths: list[str]) -> bool:
    return bool(set(paths) & DISCOVERY_PRODUCER_FILES) and all(
        path in DISCOVERY_PRODUCER_FILES
        or path in DISCOVERY_SUPPORT_FILES
        or path.startswith("tests/test_discovery_")
        or path.startswith("tests/replay/discovery_")
        for path in paths
    )


def verified_successor_close(root: Path, push_sha: str, main_sha: str) -> str:
    """Adopt an actually published new close, never merely an expected run.

    No waiting, no dispatch, no reliance on a title alone. If producer is
    running/failed/unpublished, the original full push check remains due.
    """
    if push_sha == main_sha or not ancestor(root, push_sha, main_sha):
        return ""
    pushed, newest = current(root, push_sha), current(root, main_sha)
    if pushed.get("latest_snapshot") == newest.get("latest_snapshot"):
        return ""
    candidate = git_text(root, "log", "-1", "--format=%H", main_sha, "--", "data/state/CURRENT.json")
    if not candidate or candidate == push_sha or not ancestor(root, push_sha, candidate):
        return ""
    if git_text(root, "show", "-s", "--format=%s", candidate) not in PRODUCER_SUBJECTS:
        return ""
    source = newest.get("snapshot_commit")
    if not isinstance(source, str) or not ancestor(root, push_sha, source) or not ancestor(root, source, candidate):
        return ""
    code = tree_digest(root, push_sha, STABLE_PATHS)
    if not (code == tree_digest(root, source, STABLE_PATHS)
            == tree_digest(root, candidate, STABLE_PATHS)
            == tree_digest(root, main_sha, STABLE_PATHS)):
        return ""
    # The existing canonical close producer contract must hold at both commits
    # and all guarded account / projection / snapshot facts must still match.
    expected = close_identity(root, read_bytes=lambda path: read_commit(root, candidate, path))
    actual = close_identity(root, read_bytes=lambda path: read_commit(root, main_sha, path))
    if expected != actual or batch_guard(root, candidate) != batch_guard(root, main_sha):
        return ""
    return candidate


def audit_identity(root: Path, commit: str, overlay_commit: str | None = None) -> dict:
    # The frozen commit tree includes all tracked facts, code, and previous
    # report; explicit latest-US alignment is the only external worktree
    # overlay before the validator. Bind its exact bytes as well.
    return {
        "schema_version": "1.0",
        "commit": commit,
        "tree": git_text(root, "rev-parse", f"{commit}^{{tree}}"),
        "us_overlays": {path: digest(read_commit(root, overlay_commit, path) if overlay_commit else (root / path).read_bytes()) for path in US_OVERLAYS},
        "main_guard": batch_guard(root, commit),
    }


def reusable_close_report(report: dict, identity: dict, close_sha: str, close_batch: dict, guard: dict) -> bool:
    """Only repeat acceptance of the very same already accepted publication.

    This is a historical publication acceptance receipt, not proof of current
    live quote freshness. Scheduled and manual unbound audits always rerun.
    Older reports without the exact input binding are never reused.
    """
    binding = report.get("close_publication_acceptance") or {}
    readback = report.get("execution_quality_publish_readback") or {}
    return bool(
        close_sha and report.get("status") in {"PASS", "WARNING"}
        and report.get("hard_error_count") == 0 and report.get("errors") == []
        and isinstance(report.get("warnings"), list)
        and isinstance(report.get("checks"), list) and report["checks"]
        and all(isinstance(x, dict) and x.get("status") != "FAIL" for x in report["checks"])
        and report.get("persisted_at_beijing")
        and (report.get("commit_audit") or {}).get("checked_commit") == close_sha
        and binding == {"published_commit": close_sha, "batch": close_batch}
        and report.get("acceptance_inputs") == identity
        and identity.get("main_guard") == guard
        and readback.get("status") == "MATCHES_AUDIT_PROJECTION"
        and readback.get("audit_projection_digest")
        and readback.get("audit_projection_digest") == readback.get("main_projection_digest")
    )


def verified_workflow_receipt(report: dict) -> bool:
    """A persisted zero-error report alone isn't a successful workflow receipt."""
    run_id = str((report.get("repository") or {}).get("github_run_id") or "")
    if not run_id.isdigit():
        return False
    result = subprocess.check_output(
        ["gh", "run", "view", run_id, "--json", "conclusion,status,workflowName"],
        cwd=ROOT, stderr=subprocess.PIPE,
    )
    receipt = json.loads(result)
    return (receipt.get("status") == "completed" and receipt.get("conclusion") == "success"
            and receipt.get("workflowName") == "ETF system consistency")


def early_reusable_receipt(root: Path, close_sha: str, main_sha: str) -> str:
    """Fast-path scope read; shallow ancestry failure means run the full lane."""
    if not re.fullmatch(r"[0-9a-f]{40}", close_sha) or not ancestor(root, close_sha, main_sha):
        return ""
    identity = audit_identity(root, close_sha, overlay_commit=main_sha)
    batch = json.loads(close_identity(root, read_bytes=lambda path: read_commit(root, close_sha, path)))
    report = json.loads(read_commit(root, main_sha, "data/state/system_consistency.json"))
    if reusable_close_report(report, identity, close_sha, batch, batch_guard(root, main_sha)) and verified_workflow_receipt(report):
        return str((report.get("repository") or {})["github_run_id"])
    return ""


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("discovery-only")
    p = sub.add_parser("successor")
    p.add_argument("push_sha")
    p.add_argument("main_sha")
    p = sub.add_parser("identity")
    p.add_argument("commit")
    p = sub.add_parser("guard")
    p.add_argument("commit")
    p = sub.add_parser("early-reuse")
    p.add_argument("close_sha")
    p.add_argument("main_sha")
    p = sub.add_parser("reuse")
    p.add_argument("identity", type=Path)
    p.add_argument("close_batch", type=Path)
    p.add_argument("close_sha")
    p.add_argument("main_sha")
    args = parser.parse_args()
    if args.command == "discovery-only":
        return 0 if discovery_only_change(sys.stdin.read().splitlines()) else 1
    if args.command == "successor":
        try:
            print(verified_successor_close(ROOT, args.push_sha, args.main_sha))
        except (OSError, ValueError, AttributeError, TypeError, subprocess.SubprocessError, KeyError):
            # Fail closed to the original full push acceptance.
            print("")
        return 0
    if args.command == "early-reuse":
        try:
            receipt = early_reusable_receipt(ROOT, args.close_sha, args.main_sha)
            if receipt:
                print(receipt)
                return 0
        except (OSError, ValueError, AttributeError, TypeError, subprocess.SubprocessError, KeyError):
            pass
        return 1
    if args.command == "identity":
        print(json.dumps(audit_identity(ROOT, args.commit), sort_keys=True))
    elif args.command == "guard":
        print(json.dumps(batch_guard(ROOT, args.commit), sort_keys=True))
    else:
        try:
            report = json.loads(read_commit(ROOT, args.main_sha, "data/state/system_consistency.json"))
            identity = json.loads(args.identity.read_text())
            close_batch = json.loads(args.close_batch.read_text())
            if reusable_close_report(report, identity, args.close_sha, close_batch, batch_guard(ROOT, args.main_sha)) and verified_workflow_receipt(report):
                print((report.get("repository") or {})["github_run_id"])
                return 0
        except (OSError, ValueError, AttributeError, TypeError, subprocess.SubprocessError, KeyError):
            pass
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
