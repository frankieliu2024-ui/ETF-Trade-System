import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from maintenance_guard import parse_report_time, report_time_precedes
from runtime_self_heal import load_consistency_report


class CorrectionAcceptanceHandoffTests(unittest.TestCase):
    def test_iso_offsets_are_compared_as_instants(self):
        self.assertTrue(report_time_precedes(
            "2026-12-31T16:38:53+08:00", "2026-12-31T09:02:57Z"))
        self.assertFalse(report_time_precedes(
            "2026-12-31T17:03:10+08:00", "2026-12-31T09:02:57Z"))
        self.assertFalse(report_time_precedes(
            "2026-12-31T09:02:57Z", "2026-12-31T17:02:57+08:00"))
        self.assertIsNone(parse_report_time("not-a-time"))
        self.assertIsNone(parse_report_time("2026-12-31T09:02:57"))
        self.assertFalse(report_time_precedes("", "2026-12-31T09:02:57Z"))

    def test_guard_can_read_the_exact_audited_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "audited.json"
            report.write_text('{"status": "WARNING", "hard_error_count": 0}', encoding="utf-8")
            self.assertEqual(load_consistency_report(report)["hard_error_count"], 0)
            self.assertEqual(load_consistency_report(report)["status"], "WARNING")

    def test_account_owner_hands_off_without_waiting_or_replaying(self):
        workflow = (ROOT / ".github/workflows/account-fact-maintenance.yml").read_text()
        correction = workflow.split("\n  trade-fact-correction:", 1)[1]
        handoff = correction.split("- name: Hand off exact published correction", 1)[1]
        self.assertIn('--verify-attribution', correction.split("- name: Hand off exact published correction", 1)[0])
        self.assertIn('trade_correction_publication_sha="$PUBLISHED_SHA"', handoff)
        self.assertIn('trade_correction_request_path="$REQUEST_PATH"', handoff)
        self.assertNotIn("sleep 10", handoff)
        self.assertNotIn("apply_trade_fact_correction.py", handoff)
        self.assertNotIn("Full correction and consistency closure verified", handoff)

    def test_consistency_owner_retains_failure_and_checks_projection(self):
        workflow = (ROOT / ".github/workflows/system-consistency.yml").read_text()
        self.assertIn("finish_persistence", workflow)
        self.assertIn('if [[ "$maintenance_guard_status" -ne 0 ]]; then', workflow)
        self.assertIn('"$audited_execution_quality" != "$published_execution_quality"', workflow)
        self.assertIn("then finish_persistence; exit 0; fi", workflow)
        self.assertIn("trade_correction_acceptance", workflow)
        self.assertIn("trade_correction_attempt", workflow)
        self.assertIn("if guard_ok and", workflow)

    def test_guard_uses_same_report_for_self_healing(self):
        guard = (ROOT / "scripts/maintenance_guard.py").read_text()
        self.assertIn("reassess_runtime_health(consistency_report_path=consistency_path())", guard)


if __name__ == "__main__":
    unittest.main()
