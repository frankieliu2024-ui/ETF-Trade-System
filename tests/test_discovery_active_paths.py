import unittest

from scripts.formal_etf_opportunity_discovery import _active_opportunity_classes


class DiscoveryActivePathTests(unittest.TestCase):
    def test_intraday_strength_without_history_is_not_startup_path(self):
        row = {
            "change_pct": 4.2,
            "price": 1.0,
            "amount": 20_000_000,
            "volume_ratio": 1.5,
            "return_60d_pct": None,
            "_low_cost_return_20d_pct": None,
            "_low_cost_return_5d_pct": None,
            "_broad_return_median_pct": 0.5,
        }
        classes = _active_opportunity_classes(row)
        self.assertNotIn("ACTIVE_STARTUP", classes)
        self.assertIn("ACTIVE_ROTATION_DIFFUSION", classes)

    def test_historical_context_can_still_confirm_startup_path(self):
        row = {
            "change_pct": 2.0,
            "price": 1.0,
            "amount": 20_000_000,
            "volume_ratio": 1.2,
            "return_60d_pct": 8.0,
            "_low_cost_return_20d_pct": 1.0,
            "_low_cost_return_5d_pct": 0.8,
        }
        self.assertIn("ACTIVE_STARTUP", _active_opportunity_classes(row))


if __name__ == "__main__":
    unittest.main()
