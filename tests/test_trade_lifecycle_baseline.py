import unittest

from scripts.trade_lifecycle_baseline import initialize_trade_lifecycle_baseline


class TradeLifecycleBaselineTests(unittest.TestCase):
    def test_trial_buy_starts_t3_and_resets_protection_baseline(self):
        result = initialize_trade_lifecycle_baseline({
            "lifecycle": "Trial",
            "side": "BUY",
            "quantity": 5400,
            "price": 0.923,
            "executed_at_beijing": "2026-12-16T14:32:02+08:00",
        })
        self.assertEqual(result["lifecycle_status"], "ACTIVE_TRIAL")
        self.assertEqual(result["trial_decision_status"], "PENDING_T_PLUS_3_DECISION")
        self.assertEqual(result["fixed_ratio_baseline_status"], "RESET_FROM_CONFIRMED_BUY")
        self.assertFalse(result["fixed_ratio_protection_started"])
        self.assertIsNone(result["fixed_ratio_peak_return_pct"])

    def test_sell_preserves_existing_protection_cycle(self):
        result = initialize_trade_lifecycle_baseline({
            "lifecycle": "退出",
            "side": "SELL",
            "quantity": 100,
            "price": 1.2,
            "executed_at_beijing": "2026-12-16T14:32:02+08:00",
        })
        self.assertEqual(result["fixed_ratio_baseline_status"], "PRESERVE_EXISTING_CYCLE")


if __name__ == "__main__":
    unittest.main()
