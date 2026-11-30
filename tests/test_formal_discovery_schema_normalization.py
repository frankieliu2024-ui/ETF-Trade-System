import unittest

from scripts.state_manager import formal_discovery_candidates


class FormalDiscoverySchemaNormalizationTests(unittest.TestCase):
    def test_reads_current_nested_persisted_shape(self):
        candidate = {"code": "159310", "historical_context": {"volume_amount_trend": "STABLE"}}
        payload = {"status": "DEGRADED", "candidate_count": 1, "discovery": {"candidates": [candidate]}}
        self.assertEqual(formal_discovery_candidates(payload), [candidate])

    def test_keeps_legacy_flat_shape_compatible(self):
        candidate = {"code": "588790"}
        payload = {"status": "READY", "candidates": [candidate]}
        self.assertEqual(formal_discovery_candidates(payload), [candidate])

    def test_does_not_treat_invalid_shape_as_candidates(self):
        self.assertEqual(formal_discovery_candidates({"discovery": {"candidates": "invalid"}}), [])


if __name__ == "__main__":
    unittest.main()
