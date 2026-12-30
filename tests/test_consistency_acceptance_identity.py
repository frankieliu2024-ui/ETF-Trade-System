from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts.consistency_acceptance_identity import (
    US_OVERLAYS, audit_identity, batch_guard, discovery_only_change, early_reusable_receipt,
    reusable_close_report, verified_successor_close, verified_workflow_receipt,
)
from scripts.close_consistency_handoff import close_identity


ROOT = Path(__file__).resolve().parents[1]


class ConsistencyAcceptanceIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "acceptance-test@example.invalid")
        self.git("config", "user.name", "Acceptance test")
        self.put("scripts/formal_etf_opportunity_discovery.py", "OLD")
        self.put("ETF规则_MASTER.md", "old master")
        self.put("events/trades/t1.json", {"shares": 100})
        self.put("requests/live_snapshot/t1.json", {"status": "COMPLETED"})
        for path in US_OVERLAYS:
            self.put(path, {"fresh": "old"})
        self.account = {"account_snapshot_id": "account-1", "cash": 100,
                        "updated_at": "2026-12-30T15:53:00+08:00"}
        self.put("data/state/account_fact.json", self.account)
        self.publish_close("154000", "a" * 40)
        self.old = self.commit("old published close")
        self.put("scripts/formal_etf_opportunity_discovery.py", "NEW")
        self.merged = self.commit("new Discovery")
        self.publish_close("171157", self.merged)
        self.published = self.commit("data: publish complete A-share snapshot batch")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, stderr=subprocess.PIPE).decode().strip()

    def put(self, path, value):
        dest = self.root / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(value) if isinstance(value, (dict, list)) else value, encoding="utf-8")

    def commit(self, title):
        self.git("add", "-A")
        self.git("commit", "-qm", title)
        return self.git("rev-parse", "HEAD")

    def publish_close(self, stamp, source):
        snapshot = f"data/market/snapshots/2026-12-30_{stamp}.json"
        self.current = {
            "market_date": "2026-12-30", "latest_valid_node": "close",
            "latest_snapshot": snapshot, "snapshot_commit": source,
            "account_snapshot_id": self.account["account_snapshot_id"],
            "account_fact_updated_at": self.account["updated_at"],
        }
        proof = {
            "verified_session_close": True, "latest_snapshot": snapshot,
            "market_date": "2026-12-30", "effective_market_time_beijing": "2026-12-30T15:00:00+08:00",
        }
        self.put(snapshot, {"price": stamp})
        self.put("data/state/CURRENT.json", self.current)
        self.put("data/state/review_context.json", {"current": self.current, "close_data_contract": proof})
        self.put("data/state/formal_discovery_current.json", {"snapshot": snapshot})
        self.put("data/state/query_context.json", {"current": self.current})
        self.put("data/state/decision_context.json", {"current": self.current})

    def test_verified_successor_close_joins_merge_to_producer_not_precursor(self):
        self.assertEqual(verified_successor_close(self.root, self.merged, self.published), self.published)
        self.assertEqual(verified_successor_close(self.root, self.merged, self.merged), "")
        # No need to wait for a producer that is running/queued/failed without
        # an actual new verified publication; full push check remains.
        self.put("data/state/self_healing_status.json", {"status": "RUNNING"})
        not_published = self.commit("producer requested")
        self.assertEqual(verified_successor_close(self.root, self.merged, not_published), self.published)

    def test_no_coalescence_for_no_publication_or_incomplete_or_old_code(self):
        self.git("reset", "--hard", self.merged)
        self.put("data/state/self_healing_status.json", {"status": "FAILED"})
        failed = self.commit("producer failed before publication")
        self.assertEqual(verified_successor_close(self.root, self.merged, failed), "")
        self.publish_close("171157", self.old)
        wrong_source = self.commit("data: publish complete A-share snapshot batch")
        self.assertEqual(verified_successor_close(self.root, self.merged, wrong_source), "")
        self.publish_close("181000", self.merged)
        self.put("data/state/review_context.json", {"current": {"latest_snapshot": "old"}})
        bad = self.commit("data: publish complete A-share snapshot batch")
        with self.assertRaises(ValueError):
            verified_successor_close(self.root, self.merged, bad)

    def test_coalescence_requires_same_code_and_same_business_facts(self):
        self.put(US_OVERLAYS[0], {"fresh": "new"})
        pulse = self.commit("independent US pulse")
        self.assertEqual(verified_successor_close(self.root, self.merged, pulse), self.published)
        self.put("requests/live_snapshot/t2.json", {"status": "COMPLETED"})
        decision_changed = self.commit("new formal decision")
        self.assertEqual(verified_successor_close(self.root, self.merged, decision_changed), "")
        self.git("reset", "--hard", pulse)
        self.put("ETF规则_MASTER.md", "new rules")
        later_code = self.commit("new MASTER")
        self.assertEqual(verified_successor_close(self.root, self.merged, later_code), "")
        self.git("reset", "--hard", pulse)
        self.put("data/state/account_fact.json", {**self.account, "cash": 99})
        later_cash = self.commit("account corrected")
        self.assertNotEqual(batch_guard(self.root, self.published), batch_guard(self.root, later_cash))
        self.assertEqual(verified_successor_close(self.root, self.merged, later_cash), "")

    def test_discovery_allowlist_excludes_rules_account_and_unknown(self):
        paths = ["scripts/formal_etf_opportunity_discovery.py", ".github/workflows/system-consistency.yml",
                 "tests/replay/discovery_20261230_participation_recovery_fixture.json",
                 "tests/test_consistency_acceptance_identity.py"]
        self.assertTrue(discovery_only_change(paths))
        for extra in ["ETF规则_MASTER.md", "data/state/account_fact.json", "requests/live_snapshot/new.json",
                      "scripts/unrelated.py", "docs/unknown.md"]:
            self.assertFalse(discovery_only_change(paths + [extra]))
        self.assertFalse(discovery_only_change([".github/workflows/system-consistency.yml"]))

    def test_repeat_exact_close_receipt_requires_zero_errors_and_readback(self):
        identity = audit_identity(self.root, self.published)
        batch = json.loads(close_identity(self.root))
        guard = batch_guard(self.root, self.published)
        report = {
            "status": "WARNING", "hard_error_count": 0, "errors": [], "warnings": ["historic"],
            "checks": [{"status": "PASS", "name": "fixture"}], "persisted_at_beijing": "now",
            "commit_audit": {"checked_commit": self.published},
            "close_publication_acceptance": {"published_commit": self.published, "batch": batch},
            "acceptance_inputs": identity,
            "execution_quality_publish_readback": {
                "status": "MATCHES_AUDIT_PROJECTION", "audit_projection_digest": "d", "main_projection_digest": "d",
            },
        }
        def reusable(value, candidate_identity=identity, candidate_guard=guard):
            return reusable_close_report(value, candidate_identity, self.published, batch, candidate_guard)
        self.assertTrue(reusable(report))
        for key, value in [("status", "FAIL"), ("hard_error_count", 1), ("errors", ["bad"]),
                           ("checks", []), ("acceptance_inputs", {}), ("commit_audit", {}),
                           ("close_publication_acceptance", {}), ("execution_quality_publish_readback", {})]:
            with self.subTest(key=key):
                self.assertFalse(reusable({**report, key: value}))
        actual = copy.deepcopy(identity)
        actual["us_overlays"][US_OVERLAYS[0]] = "changed"
        self.assertFalse(reusable(report, actual))
        actual_guard = dict(guard, batch_digest="changed")
        self.assertFalse(reusable(report, candidate_guard=actual_guard))

    def test_early_scope_reuses_only_branch_ancestor_and_actual_overlay(self):
        identity = audit_identity(self.root, self.published)
        batch = json.loads(close_identity(self.root))
        receipt = {
            "status": "PASS", "hard_error_count": 0, "errors": [], "warnings": [],
            "checks": [{"status": "PASS", "name": "fixture"}], "persisted_at_beijing": "now",
            "commit_audit": {"checked_commit": self.published},
            "close_publication_acceptance": {"published_commit": self.published, "batch": batch},
            "acceptance_inputs": identity, "repository": {"github_run_id": "123"},
            "execution_quality_publish_readback": {
                "status": "MATCHES_AUDIT_PROJECTION", "audit_projection_digest": "d", "main_projection_digest": "d",
            },
        }
        self.put("data/state/system_consistency.json", receipt)
        report_commit = self.commit("persist report")
        with patch("scripts.consistency_acceptance_identity.verified_workflow_receipt", return_value=True):
            self.assertEqual(early_reusable_receipt(self.root, self.published, report_commit), "123")
            self.assertEqual(early_reusable_receipt(self.root, "f" * 40, report_commit), "")
            self.assertEqual(early_reusable_receipt(self.root, self.published, self.merged), "")
            self.put(US_OVERLAYS[0], {"fresh": "changed"})
            newer = self.commit("new US overlay")
            self.assertEqual(early_reusable_receipt(self.root, self.published, newer), "")
        with patch("scripts.consistency_acceptance_identity.verified_workflow_receipt", return_value=False):
            self.assertEqual(early_reusable_receipt(self.root, self.published, report_commit), "")

    def test_requiring_workflow_completed_success_not_merely_persisted_json(self):
        report = {"repository": {"github_run_id": "123"}}
        good = {"status": "completed", "conclusion": "success", "workflowName": "ETF system consistency"}
        with patch("scripts.consistency_acceptance_identity.subprocess.check_output", return_value=json.dumps(good)):
            self.assertTrue(verified_workflow_receipt(report))
        for status, conclusion in [("in_progress", ""), ("completed", "cancelled"), ("completed", "failure")]:
            with patch("scripts.consistency_acceptance_identity.subprocess.check_output", return_value=json.dumps({**good, "status": status, "conclusion": conclusion})):
                self.assertFalse(verified_workflow_receipt(report))
        self.assertFalse(verified_workflow_receipt({}))

    def test_stale_guard_ignores_audit_receipt_and_us_change_not_canonical_facts(self):
        original = batch_guard(self.root, self.published)
        self.put("data/state/system_consistency.json", {"status": "PASS"})
        self.put("data/state/maintenance_health.json", {"status": "PASS"})
        self.put(US_OVERLAYS[0], {"fresh": "advanced"})
        next_main = self.commit("independent overlays and audit receipt")
        self.assertEqual(batch_guard(self.root, next_main), original)
        self.put("events/decisions/new.json", {"action": "none"})
        later = self.commit("formal decision archived")
        self.assertNotEqual(batch_guard(self.root, later), original)

    def test_damaged_or_missing_current_still_has_a_diagnostic_guard(self):
        self.put("data/state/CURRENT.json", ["malformed shape"])
        damaged = self.commit("invalid CURRENT shape")
        self.assertEqual(batch_guard(self.root, damaged)["snapshot"], "")
        self.assertNotEqual(batch_guard(self.root, damaged), batch_guard(self.root, self.published))
        (self.root / "data/state/CURRENT.json").unlink()
        absent = self.commit("missing CURRENT")
        self.assertEqual(batch_guard(self.root, absent)["snapshot"], "")
        self.assertNotEqual(batch_guard(self.root, absent), batch_guard(self.root, damaged))

    def test_preserved_controller_on_frozen_checkout_uses_workspace_root(self):
        ctl = self.root.parent / "controller"
        ctl.mkdir()
        for name in ("consistency_acceptance_identity.py", "close_consistency_handoff.py"):
            shutil.copy(ROOT / "scripts" / name, ctl / name)
        result = subprocess.check_output(
            ["python", str(ctl / "consistency_acceptance_identity.py"), "guard", self.published],
            cwd=self.root, env={**os.environ, "ETF_SYSTEM_ROOT": str(self.root)},
        )
        self.assertEqual(json.loads(result), batch_guard(self.root, self.published))

    def test_workflow_wires_guard_reuse_and_keeps_full_fallback(self):
        source = (ROOT / ".github/workflows/system-consistency.yml").read_text()
        self.assertIn("Original full push acceptance retained.", source)
        self.assertIn("git fetch --no-tags --unshallow origin +refs/heads/main:refs/remotes/origin/main", source)
        self.assertIn("actions: read", source)
        self.assertIn("early-reuse", source)
        self.assertIn("needs.scope.outputs.accepted_receipt == ''", source)
        self.assertIn('echo "reused=true"', source)
        self.assertIn("steps.acceptance_reuse.outputs.reused != 'true'", source)
        self.assertLess(source.index("Acceptance superseded::Code"), source.index("git add data/state/system_consistency.json"))


if __name__ == "__main__":
    unittest.main()
