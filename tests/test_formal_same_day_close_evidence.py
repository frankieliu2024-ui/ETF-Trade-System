from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest

from scripts.state_manager import project_market_evidence_status


class FormalSameDayCloseEvidenceTests(unittest.TestCase):
    def test_close_selection_does_not_relax_pit_or_intraday_freshness(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = "close.json"
            market_date = "2026-12-25"
            captured = f"{market_date}T16:51:06+08:00"
            row = {"quality_status": "PASS", "open": 1, "low": 1, "high": 1, "close": 1,
                   "volume": 100, "amount": 100, "as_of_beijing": captured}
            close = {"market_date": market_date, "node": "close", "planned_time": "15:00",
                     "captured_at_beijing": captured, "quality_status": "PASS", "rows": [row]}
            current = {"market_date": market_date, "latest_valid_node": "close", "node_status": "READY",
                       "captured_at": captured, "latest_snapshot": rel}
            freshness = {"status": "STALE", "age_seconds": 15870}

            def project(stamp, snapshot=close, cur=current, fresh=freshness):
                (root / rel).write_text(json.dumps(snapshot), encoding="utf-8")
                return project_market_evidence_status(root, cur, fresh, datetime.fromisoformat(stamp))

            cutoff = f"{market_date}T21:15:36+08:00"
            result = project(cutoff)
            self.assertEqual(result["status"], "VERIFIED_SESSION_CLOSE")
            self.assertEqual(result["effective_market_time_beijing"], f"{market_date}T15:00:00+08:00")
            self.assertEqual(result["capture_freshness_status"], "STALE")
            self.assertEqual(result["age_seconds"], 15870)
            self.assertFalse(result["is_intraday_live_quote"])
            self.assertEqual(freshness["status"], "STALE")
            for timestamp, snap, cur in (
                ("2026-12-28T10:00:00+08:00", close, current),
                (f"{market_date}T16:45:00+08:00", close, current),
                (cutoff, {**close, "market_date": "2026-12-24"}, current),
                (cutoff, {**close, "quality_status": "DEGRADED"}, current),
                (cutoff, {**close, "rows": [{**row, "amount": None}]}, current),
                (cutoff, {**close, "rows": [{**row, "as_of_beijing": f"{market_date}T22:00:00+08:00"}]}, current),
                (cutoff, close, {**current, "captured_at": f"{market_date}T16:55:00+08:00"}),
                (cutoff, close, {**current, "latest_valid_node": "live"}),
                (cutoff, close, {**current, "node_status": "DEGRADED"}),
            ):
                with self.subTest(timestamp=timestamp, snapshot=snap, current=cur):
                    self.assertEqual(project(timestamp, snap, cur), freshness)
            for status in ("FRESH", "DEGRADED", "STALE"):
                live = {"status": status, "age_seconds": 900}
                self.assertEqual(project(cutoff, cur={**current, "latest_valid_node": "live"}, fresh=live), live)


if __name__ == "__main__":
    unittest.main()
