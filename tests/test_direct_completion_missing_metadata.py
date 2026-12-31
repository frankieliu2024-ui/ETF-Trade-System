"""Task-contract completions remain deliverable without optional audit metadata."""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import notification_center as center
import run_guarded_notification as guard


class DirectCompletionMissingMetadataTests(unittest.TestCase):
    def test_all_three_task_shapes_and_conflicts(self):
        for kind, name in (("ETF_TRADE_REVIEW", "ETF交易复盘"),
                           ("ETF_SYSTEM_REVIEW", "ETF系统复核"),
                           ("ETF_FORMAL_DECISION", "ETF正式决策")):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "request-1__scheduled_review_completion.json"
                body = f"【{name}】2026-12-31\n\n冻结正文\n"
                data = {"task_name": name, "task_id": None, "task_run_id": None,
                        "occurrence_id": None, "request_id": "request-1", "market_date": "2026-12-31",
                        "report_type": kind, "entry_mode": "MANUAL_SCHEDULED_TASK",
                        "source": "CHATGPT_MANUAL_SCHEDULED_FORMAL_ANALYSIS", "final_content": body}
                def write(payload):
                    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                write(data)
                event = center.formal_content_event(path)
                self.assertIsNotNone(event)
                self.assertEqual(event["content"], body)
                self.assertEqual(event["content_hash"], hashlib.sha256(body.encode()).hexdigest())
                self.assertEqual(event["task_id"], "")
                self.assertEqual(event["task_run_id"], "")
                self.assertEqual(event["occurrence_id"], "")
                self.assertEqual(event["identity_status"], "REQUEST_BOUND_PLATFORM_ID_UNAVAILABLE")
                write({**data, "request_type": "SCHEDULED_REVIEW_COMPLETION"})
                self.assertEqual(center.formal_content_event(path)["idempotency_key"], event["idempotency_key"])
                for change in ({"request_id": "different"}, {"task_name": "other"},
                               {"request_type": "BUSINESS_DECISION_SOURCE"}, {"content_hash": "bad"},
                               {"presentation_binding": {"full_content": "changed"}},
                               {"presentation_binding": {"request_id": "other"}},
                               {"final_content": ""}, {"market_date": ""}):
                    write({**data, **change})
                    self.assertIsNone(center.formal_content_event(path), change)

    def test_guard_routes_exact_body_without_network(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "request-2__scheduled_review_completion.json"
            path.write_text(json.dumps({"task_name": "ETF交易复盘", "report_type": "ETF_TRADE_REVIEW",
                "request_id": "request-2", "market_date": "2026-12-31", "final_content": "原文\n"},
                ensure_ascii=False), encoding="utf-8")
            captured = []
            def fake_main():
                captured.append(center.choose_event("event"))
                return 0
            with patch.object(center, "main", side_effect=fake_main):
                self.assertEqual(guard._run_center("event", str(path)), 0)
            self.assertEqual(captured[0]["content"], "原文\n")

    def test_workflow_attempt_precedes_dispatch_projection(self):
        workflow = Path(".github/workflows/decision-notification.yml").read_text(encoding="utf-8")
        self.assertLess(workflow.index("Send material user-action notification"),
                        workflow.index("Project Scheduled Review completion to canonical review event"))
        self.assertLess(workflow.index("Send material user-action notification"),
                        workflow.index("Project Formal Decision completion to canonical review event"))


if __name__ == "__main__":
    unittest.main()
