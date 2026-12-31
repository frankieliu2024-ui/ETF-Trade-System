from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import notification_center
import run_guarded_notification as guarded


class ReportTransportRetryTests(unittest.TestCase):
    def _center_with_state(self, directory: str, response: dict, source: str = "report-delivery:test"):
        state_path = Path(directory) / "notification_center.json"
        state_path.write_text(json.dumps({
            "notifications": [{
                "source_event_id": source,
                "event_type": "REPORT_DELIVERY_REQUEST",
                "lifecycle_status": "FAILED",
                "last_attempted_at": "2026-09-14T09:30:28+08:00",
                "response": response,
            }]
        }), encoding="utf-8")
        return SimpleNamespace(STATE=Path(directory), read_json=notification_center.read_json)

    def test_only_explicit_provider_rejection_is_retryable(self):
        cases = [
            ({"http_status": 200, "pushplus_code": 500, "pushplus_message": "rejected"}, True),
            ({"http_status": 200, "pushplus_code": 200}, False),
            ({"http_status": 200, "pushplus_code": None}, False),
            ({"error": "URLError", "message": "The handshake operation timed out"}, False),
            ({"error": "TimeoutError", "message": "timed out while reading response"}, False),
            ({"error": "HTTPError", "message": "HTTP Error 504: Gateway Timeout"}, False),
        ]
        for response, expected in cases:
            with self.subTest(response=response), tempfile.TemporaryDirectory() as directory:
                center = self._center_with_state(directory, response)
                self.assertEqual(guarded._report_retryable_transport_failure(
                    center, {"source_event_id": "report-delivery:test"}), expected)

    def test_wrong_report_identity_does_not_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            center = self._center_with_state(directory, {"http_status": 200, "pushplus_code": 500})
            self.assertFalse(guarded._report_retryable_transport_failure(
                center, {"source_event_id": "report-delivery:other"}))

    def test_report_center_retries_with_fixed_bound_and_preserves_event(self):
        event = {
            "source_event_id": "report-delivery:test",
            "event_type": "REPORT_DELIVERY_REQUEST",
            "title": "report",
        }
        with patch.object(notification_center, "choose_event", return_value=event), \
             patch.object(notification_center, "main", side_effect=[1, 0]) as main_mock, \
             patch.object(guarded, "_report_retryable_transport_failure", return_value=True) as retry_mock, \
             patch.object(guarded.time, "sleep") as sleep_mock, \
             patch.object(guarded, "notification_evidence_error", return_value=None):
            result = guarded._run_center("event")
        self.assertEqual(result, 0)
        self.assertEqual(main_mock.call_count, 2)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [2.0])
        self.assertEqual(retry_mock.call_count, 1)
        self.assertTrue(all(call.args[1] is event for call in retry_mock.call_args_list))

    def test_report_center_stops_after_bounded_persistent_failure(self):
        event = {
            "source_event_id": "report-delivery:test",
            "event_type": "REPORT_DELIVERY_REQUEST",
            "title": "report",
        }
        with patch.object(notification_center, "choose_event", return_value=event), \
             patch.object(notification_center, "main", return_value=1) as main_mock, \
             patch.object(guarded, "_report_retryable_transport_failure", return_value=True), \
             patch.object(guarded.time, "sleep"), \
             patch.object(guarded, "notification_evidence_error", return_value=None):
            result = guarded._run_center("event")
        self.assertEqual(result, 1)
        self.assertEqual(main_mock.call_count, 2)

    def test_non_report_center_does_not_retry(self):
        event = {"source_event_id": "system:test", "event_type": "SYSTEM_EVENT", "title": "system"}
        with patch.object(notification_center, "choose_event", return_value=event), \
             patch.object(notification_center, "main", return_value=1) as main_mock, \
             patch.object(guarded, "_report_retryable_transport_failure", return_value=True), \
             patch.object(guarded.time, "sleep"), \
             patch.object(guarded, "notification_evidence_error", return_value=None):
            result = guarded._run_center("event")
        self.assertEqual(result, 1)
        self.assertEqual(main_mock.call_count, 1)


if __name__ == "__main__":
    unittest.main()
