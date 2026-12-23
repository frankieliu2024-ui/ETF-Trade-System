import unittest

from scripts.formal_etf_opportunity_discovery import (
    _active_opportunity_classes,
    _candidate_gate_audit,
    _formal_admission_basis,
    _has_independent_candidate_basis,
)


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

    def test_relative_strength_without_history_is_not_diffusion_path(self):
        row = {
            "change_pct": 4.2,
            "price": 1.0,
            "amount": 20_000_000,
            "volume_ratio": 1.5,
            "return_60d_pct": None,
            "_low_cost_return_20d_pct": None,
            "_low_cost_return_5d_pct": None,
        }
        self.assertNotIn("ACTIVE_ROTATION_DIFFUSION", _active_opportunity_classes(row, broad_median=0.5))

    def test_relative_strength_with_history_can_still_confirm_diffusion_path(self):
        row = {
            "change_pct": 4.2,
            "price": 1.0,
            "amount": 20_000_000,
            "volume_ratio": 1.5,
            "return_60d_pct": 8.0,
            "_low_cost_return_20d_pct": 1.0,
            "_low_cost_return_5d_pct": 0.8,
        }
        self.assertIn("ACTIVE_ROTATION_DIFFUSION", _active_opportunity_classes(row, broad_median=0.5))

    def test_active_path_without_independent_state_is_rejected(self):
        row = {
            "change_pct": 3.0,
            "price": 1.0,
            "amount": 20_000_000,
            "return_60d_pct": 5.0,
            "_low_cost_return_20d_pct": 1.0,
            "_low_cost_return_5d_pct": 0.5,
        }
        history = [{"date": f"2026-01-{day:02d}", "close": 1.0, "volume": 100.0, "amount": 100.0} for day in range(1, 66)]
        classes = ["ACTIVE_RECOVERY"]
        basis = _formal_admission_basis(row, history, classes, [])
        self.assertIsNotNone(basis)
        self.assertEqual(basis["route"], "EARLY_OBSERVATION")

        audit = _candidate_gate_audit(row | {"_discovery_information_classes": classes}, history, "2026-12-18")
        self.assertEqual(audit["gate_status"], "ACCEPTED_EARLY_OBSERVATION_INPUT")
        self.assertFalse(_has_independent_candidate_basis(audit))


if __name__ == "__main__":
    unittest.main()
