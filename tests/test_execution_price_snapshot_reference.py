import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from scripts.build_execution_quality import build, execution_time_for_trade
from scripts.decision_trade_link import decision_price_for_trade


class ExecutionPriceSnapshotReferenceTests(unittest.TestCase):
    def test_exact_action_quote_hash_and_cutoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = "data/market/snapshots/2026-12-23_132540.json"
            snap = root / rel
            snap.parent.mkdir(parents=True)
            qtime = "2026-12-23T13:25:39+08:00"
            payload = {"market_date": "2026-12-23", "quality_status": "PASS", "market_phase": "CONTINUOUS_AFTERNOON",
                       "captured_at_beijing": "2026-12-23T13:25:40+08:00", "rows": [
                           {"symbol": "159307", "quality_status": "PASS", "as_of_beijing": qtime, "close": 2.0},
                       ]}

            def write_ref(obj):
                raw = json.dumps(obj).encode()
                snap.write_bytes(raw)
                return {"snapshot_path": rel, "snapshot_sha256": hashlib.sha256(raw).hexdigest(),
                        "code": "159307", "side": "SELL", "price": 2.0, "quote_as_of_beijing": qtime}

            ref = write_ref(payload)
            base = {"decision_time_beijing": "2026-12-23T13:31:26+08:00",
                    "execution_price_references": [ref]}
            trade = {"code": "159307", "side": "SELL"}
            self.assertEqual(decision_price_for_trade(base, trade, root), 2.0)
            self.assertIsNone(decision_price_for_trade(base, {**trade, "side": "BUY"}, root))
            self.assertIsNone(decision_price_for_trade(base, {**trade, "code": "159501"}, root))
            for changed in ({"price": 99}, {"snapshot_sha256": "0"*64}, {"quote_as_of_beijing": "2026-12-23T13:24:00+08:00"}):
                self.assertIsNone(decision_price_for_trade({**base, "execution_price_references": [{**ref, **changed}]}, trade, root))
            self.assertIsNone(decision_price_for_trade({**base, "execution_price_references": [ref, ref]}, trade, root))
            future = write_ref({**payload, "captured_at_beijing": "2026-12-23T15:00:00+08:00"})
            self.assertIsNone(decision_price_for_trade({**base, "execution_price_references": [future]}, trade, root))
            stale = write_ref({**payload, "captured_at_beijing": "2026-12-23T13:01:00+08:00",
                               "rows": [{**payload["rows"][0], "as_of_beijing": "2026-12-23T13:00:59+08:00"}]})
            stale["quote_as_of_beijing"] = "2026-12-23T13:00:59+08:00"
            self.assertIsNone(decision_price_for_trade({**base, "execution_price_references": [stale]}, trade, root))
            close = write_ref({**payload, "market_phase": "OUTSIDE_SESSION"})
            self.assertIsNone(decision_price_for_trade({**base, "execution_price_references": [close]}, trade, root))
            write_ref(payload)

            (root / "events/decisions").mkdir(parents=True)
            (root / "events/trades").mkdir()
            (root / "requests/live_snapshot").mkdir(parents=True)
            completion = {"task_name": "ETF正式决策", "report_type": "ETF_FORMAL_DECISION", "request_id": "t1",
                          "requested_at_beijing": base["decision_time_beijing"], "final_content": "159307 全部退出",
                          "execution_price_references": [ref]}
            (root / "requests/live_snapshot/t1__scheduled_review_completion.json").write_text(json.dumps(completion), encoding="utf-8")
            facts = {"executed_at_beijing": "2026-12-23T13:42:35+08:00", "confirmed_at_beijing": "2026-12-23T17:38:00+08:00",
                     "linked_decision_id": "FORMAL_COMPLETION:t1", "price": 1.98, "event_id": "trade1"}
            (root / "events/trades/trade1.json").write_text(json.dumps({**facts, **trade}), encoding="utf-8")
            result = build(root)
            self.assertEqual(result["cohort_metrics"]["same_day_explicit"]["verified_price_sample_count"], 1)
            self.assertEqual(result["cohort_metrics"]["same_day_explicit"]["median_broker_delay_seconds"], 669)
            self.assertEqual(result["cohort_metrics"]["same_day_explicit"]["mean_verified_adverse_execution_cost_pct"], 1.0)
            self.assertEqual(result["items"][0]["decision_price_provenance"], "EXPLICIT_VERIFIED_ACTION_SNAPSHOT")


    def test_unrelated_fill_price_and_quantity_do_not_confirm_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data/state").mkdir(parents=True)
            trade = {"event_id": "fill2", "side": "BUY", "code": "159307", "quantity": 10,
                     "price": 1, "confirmed_at_beijing": "2026-12-23T16:00:00+08:00"}
            same_price = {**trade, "event_id": "fill1", "executed_at_beijing": "2026-12-23T13:43:00+08:00"}
            p = root / "data/state/account_fact.json"
            p.write_text(json.dumps({"confirmed_trades": [same_price]}), encoding="utf-8")
            self.assertIsNone(execution_time_for_trade(root, trade, include_confirmation=False))
            p.write_text(json.dumps({"confirmed_trades": [{**same_price, "event_id": "fill2"}]}), encoding="utf-8")
            self.assertEqual(execution_time_for_trade(root, trade, include_confirmation=False), same_price["executed_at_beijing"])
