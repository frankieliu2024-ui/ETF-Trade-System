import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import notification_center as center
import process_state_sync_request as sync


class TradeReviewDirectCompletionCompatTests(unittest.TestCase):
    def test_named_trade_completion_without_optional_type(self):
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "review-1__scheduled_review_completion.json"
            body = "【ETF交易复盘】2026-12-31 12:30 上午复盘\n\n原文\n"
            data = {"task_name": "ETF交易复盘", "task_id": None, "task_run_id": None,
                    "request_id": "review-1", "market_date": "2026-12-31",
                    "report_type": "ETF_TRADE_REVIEW", "final_content": body,
                    "source": "CHATGPT_MANUAL_SCHEDULED_FORMAL_ANALYSIS",
                    "entry_mode": "MANUAL_SCHEDULED_TASK"}
            def write(value):
                p.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
            write(data)
            event = center.formal_content_event(p)
            self.assertIsNotNone(event)
            self.assertEqual(event["content"], body)
            self.assertEqual(event["content_hash"], hashlib.sha256(body.encode()).hexdigest())
            self.assertEqual(event["idempotency_key"], "ETF_TRADE_REVIEW:review-1")
            write({**data, "request_type": "SCHEDULED_REVIEW_COMPLETION"})
            self.assertEqual(center.formal_content_event(p)["idempotency_key"], event["idempotency_key"])
            for change in ({"request_type": "BUSINESS_DECISION_SOURCE"}, {"task_name": "ETF系统复核"},
                           {"request_id": "other"}, {"content_hash": "wrong"},
                           {"presentation_binding": {"full_content": "changed"}},
                           {"presentation_binding": {"request_id": "other"}}, {"final_content": ""}):
                write({**data, **change})
                self.assertIsNone(center.formal_content_event(p), change)

    def test_other_task_routes_not_promoted(self):
        for kind, name in (("ETF_FORMAL_DECISION", "ETF正式决策"), ("ETF_SYSTEM_REVIEW", "ETF系统复核")):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                p = Path(directory) / "request-1__scheduled_review_completion.json"
                payload = {"task_name": name, "report_type": kind, "request_id": "request-1",
                           "market_date": "2026-12-31", "final_content": "原文"}
                p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                self.assertIsNone(center.formal_content_event(p))
                p.write_text(json.dumps({**payload, "request_type": "SCHEDULED_REVIEW_COMPLETION"},
                                        ensure_ascii=False), encoding="utf-8")
                self.assertEqual(center.formal_content_event(p)["content"], "原文")

    def test_registered_trade_sources_reach_binding_validation(self):
        class BindingReached(Exception):
            pass

        with tempfile.TemporaryDirectory() as directory, patch.object(sync, "ROOT", Path(directory)):
            for source, mode in (("CHATGPT_MANUAL_SCHEDULED_FORMAL_ANALYSIS", "MANUAL_SCHEDULED_TASK"),
                                 ("CHATGPT_SCHEDULED_FORMAL_ANALYSIS", "AUTOMATIC_SCHEDULED_TASK")):
                payload = {"request_type": "SCHEDULED_REVIEW_COMPLETION", "source": source,
                           "formal_fact_type": "FORMAL_SCHEDULED_TRADE_REVIEW",
                           "interaction_scenario": "SCHEDULED_TRADE_REVIEW", "entry_mode": mode,
                           "market_date": "2026-12-31", "formal_review": {"review_scope": "MORNING_SESSION_STAGE_ONLY"},
                           "presentation_binding": {"task_id": "ETF交易复盘", "entry_mode": mode}}
                with patch.object(sync, "_validate_presentation_binding", side_effect=BindingReached):
                    with self.assertRaises(BindingReached):
                        sync.record_post_close_review({}, payload, delivery_only=True)
                wrong = "AUTOMATIC_SCHEDULED_TASK" if mode == "MANUAL_SCHEDULED_TASK" else "MANUAL_SCHEDULED_TASK"
                with self.assertRaisesRegex(ValueError, "source/entry_mode mismatch"):
                    sync.record_post_close_review({}, {**payload, "entry_mode": wrong}, delivery_only=True)


if __name__ == "__main__":
    unittest.main()
