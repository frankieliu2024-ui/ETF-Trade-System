import copy
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.refresh_fixed_ratio_from_market_snapshot import restore_verified_prior_peaks

class VerifiedPeakRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.account = {"account_snapshot_id": "same-batch", "positions": [
            {"code": "159501", "quantity": 2500, "cost": 2.01},
        ], "confirmed_trades": [{"code": "511270", "event_id": "one-fill", "side": "BUY",
                                 "quantity": 100, "price": 120.111, "executed_at_beijing": "2026-12-30T09:38:21+08:00"}]}
        self.old = {"positions": {"159501": {"code": "159501", "lifecycle_id": "original", "lifecycle_status": "ACTIVE",
            "baseline_cost": 2.01, "baseline_at": "2026-12-18T13:37:00+08:00", "last_quantity": 2500,
            "high_water_return_pct": (2.086 - 2.01) / 2.01 * 100, "high_water_at": "2026-12-24T14:25:28+08:00"}}}
        self.new = {"positions": {"159501": dict(self.old["positions"]["159501"], lifecycle_id="reset",
            baseline_at="2026-12-30T09:40:25+08:00", high_water_return_pct=0, high_water_at="")}}
        self.path = self.root / "data/market/snapshots/2026-12-24_142528.json"
        self.path.parent.mkdir(parents=True)
        self.snapshot = {"market_date": "2026-12-24", "node": "live", "captured_at_beijing": "2026-12-24T14:25:28+08:00",
            "quality_status": "PASS", "rows": [{"symbol": "159501", "close": 2.086, "quality_status": "PASS",
                "freshness_status": "FRESH", "market_phase": "CONTINUOUS_AFTERNOON", "tradable": True,
                "as_of_beijing": "2026-12-24T14:25:21+08:00"}]}
        self.path.write_text(json.dumps(self.snapshot))

    def replay(self, account=None):
        return restore_verified_prior_peaks(self.root, prior_state=self.old, prior_account=self.account,
                current_state=self.new, account=account or self.account)

    def test_verified_prior_peak_and_lifecycle_restored_without_mutating_inputs(self):
        previous = copy.deepcopy(self.new)
        result, report = self.replay()
        self.assertEqual(self.new, previous)
        self.assertEqual(result["positions"]["159501"]["lifecycle_id"], "original")
        self.assertAlmostEqual(result["positions"]["159501"]["high_water_return_pct"], 3.781094527363188)
        self.assertEqual(report["repaired"]["159501"]["peak_evidence"]["price"], 2.086)

    def test_missing_or_unverified_quote_never_overwrites_current(self):
        self.snapshot["rows"][0]["tradable"] = False
        self.path.write_text(json.dumps(self.snapshot))
        result, report = self.replay()
        self.assertEqual(result, self.new)
        self.assertEqual(report["skipped"]["159501"], "PEAK_QUOTE_NOT_CORROBORATED")

    def test_new_account_batch_or_trade_cannot_restore_prior_lifecycle(self):
        for changed in (dict(self.account, account_snapshot_id="new"), dict(self.account, confirmed_trades=[])):
            with self.assertRaisesRegex(ValueError, "batch or economic trades differ"):
                self.replay(changed)

    def test_changed_cost_is_not_guessed(self):
        self.new["positions"]["159501"]["baseline_cost"] = 2.009
        result, report = self.replay()
        self.assertEqual(result, self.new)
        self.assertIn("BASELINE_COST_CHANGED", report["skipped"]["159501"])

    def test_verified_price_revalues_changed_baseline_without_reset(self):
        # Both account snapshots already have the corrected weighted cost;
        # only prior lifecycle's denominator was stale.
        self.account["positions"][0]["cost"] = 2.0
        self.new["positions"]["159501"]["baseline_cost"] = 2.0
        result, report = self.replay()
        record = result["positions"]["159501"]
        self.assertEqual(record["lifecycle_id"], "original")
        self.assertEqual(record["baseline_cost"], 2.0)
        self.assertAlmostEqual(record["high_water_return_pct"], 4.3)
        self.assertEqual(record["peak_price"], 2.086)
        self.assertEqual(report["repaired"]["159501"]["peak_evidence"]["price"], 2.086)

    def test_new_canonical_fill_before_account_sync_prevents_recovery(self):
        self.account["updated_at"] = "2026-12-30T09:40:25+08:00"
        event = self.root / "events/trades/new-fill.json"
        event.parent.mkdir(parents=True)
        event.write_text(json.dumps({"code": "159501", "execution_status": "EXECUTED",
                                     "executed_at_beijing": "2026-12-30T13:00:00+08:00"}))
        result, report = self.replay()
        self.assertEqual(result, self.new)
        self.assertEqual(report["skipped"]["159501"], "NEW_CANONICAL_FILL_AFTER_PRIOR_ACCOUNT")
