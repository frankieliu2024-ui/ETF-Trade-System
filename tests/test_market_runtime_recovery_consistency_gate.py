from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import runtime_self_heal  # noqa: E402
from close_consistency_handoff import NotClose, close_identity, dispatch_command  # noqa: E402


class RuntimeRecoveryConsistencyGateTests(unittest.TestCase):
    def test_known_historical_case_mapping_fail_remains_global_fail_but_not_market_blocker(self):
        gate = runtime_self_heal.consistency_market_recovery_gate({
            "status": "FAIL",
            "errors": ["historical_trade_case_mapping:2026-09-09 13:30:21:515220:case_count=0"],
        })
        self.assertEqual(gate["global_status"], "FAIL")
        self.assertFalse(gate["blocks_market_recovery"])
        self.assertEqual(gate["classification"], "GLOBAL_FAIL_KNOWN_NONBLOCKING_FOR_MARKET_RECOVERY")

    def test_unknown_hard_fail_blocks_market_recovery_fail_safe(self):
        gate = runtime_self_heal.consistency_market_recovery_gate({
            "status": "FAIL",
            "errors": ["canonical_market_writer_contract:unexpected_owner"],
        })
        self.assertTrue(gate["blocks_market_recovery"])
        self.assertEqual(gate["classification"], "GLOBAL_FAIL_BLOCKS_MARKET_RECOVERY_FAIL_SAFE")

    def test_repairable_other_asset_membership_drift_allows_rebuild_but_preserves_fail(self):
        with mock.patch.object(runtime_self_heal, "_repairable_derived_membership_mismatch", return_value=True):
            gate = runtime_self_heal.consistency_market_recovery_gate({
                "status": "FAIL",
                "errors": ["stock_runtime:dynamic_account_membership: detected=['127118'] expected=[]"],
            })
        self.assertEqual(gate["global_status"], "FAIL")
        self.assertFalse(gate["blocks_market_recovery"])
        self.assertEqual(gate["classification"], "GLOBAL_FAIL_REPAIRABLE_DERIVED_MEMBERSHIP")
        self.assertIn("remains FAIL", gate["recovery_note"])

    def test_missing_expected_account_member_is_not_repairable(self):
        with mock.patch("scripts.build_stock_context.active_account_asset_codes", return_value={"stocks": {"127118"}, "other": set()}), \
             mock.patch.object(runtime_self_heal, "load_json", side_effect=lambda path, default=None: {"default_stock_layer": {"detected_non_etf_stocks": []}} if str(path).endswith("stock_context.json") else ({"positions": []} if str(path).endswith("account_fact.json") else default)):
            self.assertFalse(runtime_self_heal._repairable_derived_membership_mismatch())

    def test_extra_explicit_other_member_is_repairable_only_when_no_stock_is_missing(self):
        with mock.patch("scripts.build_stock_context.active_account_asset_codes", return_value={"stocks": set(), "other": {"127118"}}), \
             mock.patch.object(runtime_self_heal, "load_json", side_effect=lambda path, default=None: {"default_stock_layer": {"detected_non_etf_stocks": [{"code": "127118"}]}} if str(path).endswith("stock_context.json") else ({"positions": []} if str(path).endswith("account_fact.json") else default)):
            self.assertTrue(runtime_self_heal._repairable_derived_membership_mismatch())

    def test_unknown_membership_drift_remains_blocking(self):
        with mock.patch.object(runtime_self_heal, "_repairable_derived_membership_mismatch", return_value=False):
            gate = runtime_self_heal.consistency_market_recovery_gate({
                "status": "FAIL",
                "errors": ["stock_runtime:dynamic_account_membership: detected=['300750'] expected=[]"],
            })
        self.assertTrue(gate["blocks_market_recovery"])
        self.assertEqual(gate["classification"], "GLOBAL_FAIL_BLOCKS_MARKET_RECOVERY_FAIL_SAFE")


    def _assess(self, consistency: dict) -> dict:
        now = datetime.fromisoformat("2026-09-10T10:24:00+08:00")
        current = {
            "market_date": "2026-09-10",
            "captured_at": "2026-09-10T10:15:00+08:00",
            "latest_valid_node": "1015",
            "latest_snapshot": "data/market/snapshots/2026-09-10_101500.json",
            "node_status": "READY",
            "rules_version": "V2.2.31",
        }

        def fake_load(path: Path, default=None):
            text = str(path)
            if text.endswith("runtime_policy.json"):
                return {"self_healing": {"enabled": True, "watchdog_trigger_age_seconds": 780, "minimum_retrigger_seconds": 480, "max_snapshot_repair_attempts_per_hour": 2}}
            if text.endswith("a_share_trading_calendar_2026.json"):
                return {"closed_dates": []}
            if text.endswith("CURRENT.json"):
                return current
            if text.endswith("runtime_health.json"):
                return {"status": "PASS"}
            if text.endswith("system_consistency.json"):
                return consistency
            if text.endswith("formal_discovery_current.json"):
                return {
                    "status": "READY",
                    "market_date": current["market_date"],
                    "latest_snapshot": "data/market/snapshots/2026-09-10_101500.json",
                    "latest_valid_node": current["latest_valid_node"],
                }
            if text.endswith("self_healing_status.json"):
                return {}
            if text.endswith("query_context.json") or text.endswith("decision_context.json"):
                return {}
            return default

        with (
            mock.patch.object(runtime_self_heal, "load_json", side_effect=fake_load),
            mock.patch.object(runtime_self_heal, "master_version", return_value="V2.2.31"),
        ):
            return runtime_self_heal.assess(now)

    def test_nonblocking_global_fail_does_not_preempt_expected_pulse_recovery(self):
        status = self._assess({
            "status": "FAIL",
            "errors": ["historical_trade_case_mapping:2026-09-09 13:30:21:515220:case_count=0"],
        })
        self.assertEqual(status["classification"], "EXPECTED_PULSE_MISSING")
        self.assertEqual(status["recommended_action"], "REFRESH_SNAPSHOT")
        self.assertEqual(status["system_consistency_status"], "FAIL")
        self.assertFalse(status["market_recovery_consistency_gate"]["blocks_market_recovery"])

    def test_verified_overseas_quote_failure_does_not_block_a_share_recovery(self):
        detail = "phase=REGULAR required=['NDX', 'SOX'] failures=['SOX:FORMAL_US_CASH_INDEX:age=1800:freshness=STALE'] limit=900"
        error = "us_extended:live_freshness: " + detail
        check = {"name": "us_extended:live_freshness", "status": "FAIL", "detail": detail,
                 "failure_scope": "US_LIVE_QUOTE_ONLY"}
        report = {"status": "FAIL", "errors": [error], "checks": [check]}
        healthy_recovery = self._assess(report)
        self.assertEqual(healthy_recovery["system_consistency_status"], "FAIL")
        self.assertEqual(healthy_recovery["recommended_action"], "REFRESH_SNAPSHOT")
        for unsafe in (
            {"status": "FAIL", "errors": [error]},
            {**report, "checks": [{**check, "status": "WARNING"}]},
            {**report, "checks": [{**check, "detail": detail + " different"}]},
            {**report, "errors": [error, "a_share_runtime:market_date_alignment: wrong date"]},
            {**report, "errors": [error, "account_fact:canonical_conflict"]},
            {**report, "hard_error_count": 2},
        ):
            with self.subTest(unsafe=unsafe):
                self.assertEqual(self._assess(unsafe)["recommended_action"], "ESCALATE")

    def test_unknown_global_fail_preempts_market_recovery(self):
        status = self._assess({
            "status": "FAIL",
            "errors": ["canonical_market_writer_contract:unexpected_owner"],
        })
        self.assertEqual(status["classification"], "CONSISTENCY_REGRESSION")
        self.assertEqual(status["recommended_action"], "ESCALATE")
        self.assertTrue(status["market_recovery_consistency_gate"]["blocks_market_recovery"])

    def test_health_guard_only_allows_fresh_already_admitted_safe_recovery(self):
        source = (ROOT / "scripts" / "production_health_guard.py").read_text(encoding="utf-8")
        self.assertIn('self_healing_age <= 120', source)
        self.assertIn('"REFRESH_SNAPSHOT", "REBUILD_DERIVED_CONTEXTS", "SYNC_RULES_VERSION_METADATA"', source)
        self.assertIn('"status": overall', source)
        self.assertIn('if overall == "BLOCKED" and safe_recovery_admitted:', source)


class CloseConsistencyHandoffTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "data/state"
        self.state.mkdir(parents=True)
        self.current = {
            "market_date": "2026-12-29", "latest_valid_node": "close",
            "latest_snapshot": "data/market/close.json", "account_snapshot_id": "account-new",
            "account_fact_updated_at": "2026-12-29T17:05:00+08:00",
        }
        self.account = {"account_snapshot_id": "account-new", "cash": 100,
                        "updated_at": self.current["account_fact_updated_at"]}
        self.review = {"current": dict(self.current), "close_data_contract": {
            "verified_session_close": True, "latest_snapshot": self.current["latest_snapshot"],
            "market_date": self.current["market_date"], "effective_market_time_beijing": "2026-12-29T15:00:00+08:00",
        }}
        for name, payload in (("CURRENT", self.current), ("account_fact", self.account), ("review_context", self.review)):
            self.write(name, payload)

    def write(self, name, payload):
        (self.state / (name + ".json")).write_text(json.dumps(payload), encoding="utf-8")

    def test_verified_close_has_bound_handoff_and_a_cash_change_cannot_reuse_result(self):
        old = close_identity(self.root)
        self.assertEqual(json.loads(old)["snapshot"], self.current["latest_snapshot"])
        self.write("account_fact", dict(self.account, cash=99))
        self.assertNotEqual(close_identity(self.root), old)

    def test_intraday_and_old_review_do_not_dispatch_close_checks(self):
        self.write("CURRENT", dict(self.current, latest_valid_node="live"))
        with self.assertRaises(NotClose):
            close_identity(self.root)
        self.write("CURRENT", self.current)
        self.review["current"]["account_snapshot_id"] = "old"
        self.write("review_context", self.review)
        with self.assertRaisesRegex(ValueError, "exact verified batch"):
            close_identity(self.root)

    def test_only_verified_frozen_input_is_sent_to_existing_audit(self):
        sha = "a" * 40
        self.assertEqual(dispatch_command(sha), [
            "gh", "workflow", "run", "system-consistency.yml", "--ref", "main",
            "-f", "close_publication_sha=" + sha,
        ])
        with self.assertRaises(ValueError):
            dispatch_command("main")

    def test_both_producers_only_handoff_after_publication_and_audit_pins_sha(self):
        for name in ("market-snapshot.yml", "self-healing-watchdog.yml"):
            source = (ROOT / ".github/workflows" / name).read_text()
            self.assertLess(source.index("if git push origin HEAD:main; then"),
                            source.index('close_consistency_handoff.py --dispatch "$PUBLISHED_SHA"'))
            self.assertIn('echo "published_sha=$(git rev-parse HEAD)"', source)
        acceptance = (ROOT / ".github/workflows/system-consistency.yml").read_text()
        self.assertIn('git merge-base --is-ancestor "$CLOSE_PUBLICATION_SHA" origin/main', acceptance)
        self.assertIn('echo "ETF_ACCEPTANCE_SHA=$CLOSE_PUBLICATION_SHA"', acceptance)
        self.assertLess(acceptance.index('Close acceptance superseded'),
                        acceptance.index('git add data/state/system_consistency.json'))


if __name__ == "__main__":
    unittest.main()
