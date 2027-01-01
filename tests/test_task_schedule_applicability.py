import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.task_schedule_applicability import assess

ROOT = Path(__file__).resolve().parents[1]


class ScheduledApplicabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.calendar = json.loads((ROOT / "config/market/a_share_trading_calendar_2026.json").read_text())
        cls.protocol = json.loads((ROOT / "config/maintenance/task_entry_scheduling_protocol.json").read_text())

    def check(self, report, date, mode="AUTOMATIC_SCHEDULED_TASK", **extra):
        payload = {"report_type": report, "requested_at_beijing": date, "entry_mode": mode, **extra}
        return assess(payload, self.calendar, self.protocol)["status"]

    def test_confirmed_holiday_automatic_daily_skips(self):
        for report in ("ETF_FORMAL_DECISION", "ETF_TRADE_REVIEW"):
            self.assertEqual(self.check(report, "2027-01-01T10:02:42+08:00"), "SKIP")

    def test_trading_day_and_early_platform_wakeup(self):
        for report in ("ETF_FORMAL_DECISION", "ETF_TRADE_REVIEW"):
            self.assertEqual(self.check(report, "2027-01-04T08:55:33+08:00"), "RUN")
        self.assertEqual(self.check("ETF_FORMAL_DECISION", "2027-01-04T08:55:33+08:00",
                                    scheduled_node="09:00"), "RUN")
        self.assertEqual(self.check("ETF_FORMAL_DECISION", "2027-01-04T08:55:33+08:00",
                                    scheduled_node="03:00"), "SKIP")

    def test_sunday_weekly_and_system_contract_preserved(self):
        self.assertEqual(self.check("ETF_TRADE_REVIEW", "2027-01-03T20:25:00+08:00",
                                    scheduled_node="20:30"), "RUN")
        self.assertEqual(self.check("ETF_TRADE_REVIEW", "2027-01-03T12:30:00+08:00",
                                    scheduled_node="12:30"), "SKIP")
        self.assertEqual(self.check("ETF_SYSTEM_REVIEW", "2027-01-01T08:30:00+08:00"), "DEFER")
        self.assertEqual(self.check("ETF_SYSTEM_REVIEW", "2027-01-03T19:30:00+08:00"), "DEFER")

    def test_manual_holiday_and_unknown_are_not_suppressed(self):
        for report in ("ETF_FORMAL_DECISION", "ETF_TRADE_REVIEW"):
            for mode in ("MANUAL_CONVERSATION", "MANUAL_SCHEDULED_TASK"):
                self.assertEqual(self.check(report, "2027-01-01T12:30:00+08:00", mode), "RUN")
            self.assertEqual(self.check(report, "2028-01-03T12:30:00+08:00"), "UNKNOWN")
            self.assertEqual(self.check(report, "2027-01-01T12:30:00"), "UNKNOWN")
            self.assertEqual(self.check(report, "2027-01-01T12:30:00+08:00", ""), "UNKNOWN")

    def test_registered_source_and_conflicts(self):
        self.assertEqual(self.check("ETF_TRADE_REVIEW", "2027-01-01T12:30:00+08:00", "",
                                    source="CHATGPT_SCHEDULED_TRADE_REVIEW"), "SKIP")
        self.assertEqual(self.check("ETF_FORMAL_DECISION", "2027-01-01T10:00:00+08:00",
                                    "MANUAL_SCHEDULED_TASK", formal_entry_source="CHATGPT_SCHEDULED_FORMAL_ANALYSIS"), "UNKNOWN")
        self.assertEqual(self.check("ETF_FORMAL_DECISION", "2027-01-01T10:00:00+08:00",
                                    source="CHATGPT_SCHEDULED_TRADE_REVIEW"), "UNKNOWN")

    def test_beijing_date_not_utc_or_snapshot(self):
        self.assertEqual(self.check("ETF_FORMAL_DECISION", "2026-12-31T23:00:00Z",
                                    fact_binding={"market_date": "2026-12-31"}), "SKIP")

    def test_workflow_wires_both_notification_wakes(self):
        workflow = (ROOT / ".github/workflows/decision-notification.yml").read_text()
        self.assertIn("scripts/task_schedule_applicability.py --completion", workflow)
        self.assertIn('if [ "${{ steps.schedule_applicability.outputs.allowed }}" = "false" ]', workflow)
        self.assertIn("inputs.scheduled_review_completion_path != '' && steps.schedule_applicability.outputs.allowed != 'false'", workflow)
        self.assertIn("github.event_name == 'workflow_dispatch' && steps.schedule_applicability.outputs.allowed != 'false'", workflow)

    def test_cli_writes_only_local_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in ("scripts/task_schedule_applicability.py",
                        "config/market/a_share_trading_calendar_2026.json",
                        "config/maintenance/task_entry_scheduling_protocol.json"):
                target = root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text((ROOT / rel).read_text())
            target = root / "requests/live_snapshot/test__scheduled_review_completion.json"
            target.parent.mkdir(parents=True)
            target.write_text(json.dumps({"report_type": "ETF_TRADE_REVIEW",
                "entry_mode": "AUTOMATIC_SCHEDULED_TASK",
                "requested_at_beijing": "2027-01-01T12:32:18+08:00"}))
            output = root / "github_output"
            proc = subprocess.run(["python", str(root / "scripts/task_schedule_applicability.py"),
                                   "--completion", str(target), "--github-output", str(output)],
                                  text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(proc.stdout)["status"], "SKIP")
            self.assertEqual(output.read_text(), "allowed=false\n")
