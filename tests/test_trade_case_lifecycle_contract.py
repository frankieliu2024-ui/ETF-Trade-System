import unittest

from scripts.trade_case_lifecycle_contract import classify_trade_case_state


class TradeCaseLifecycleContractTests(unittest.TestCase):
    def test_linked_trial_is_explicitly_pending_formal_case_mapping(self):
        event = {
            "linked_decision_id": "FORMAL_COMPLETION:formal-1",
            "lifecycle": "Trial",
            "confirmed_at_beijing": "2026-12-16T14:32:02+08:00",
        }
        result = classify_trade_case_state(event)
        self.assertEqual(result["case_state"], "CASE_OPEN_PENDING_FORMAL_REVIEW")
        self.assertEqual(result["case_identity_status"], "NOT_YET_BOUND")

    def test_unlinked_trade_is_not_silently_called_a_case(self):
        result = classify_trade_case_state({
            "confirmed_at_beijing": "2026-12-16T14:32:02+08:00",
        })
        self.assertEqual(result["case_state"], "CASE_ATTRIBUTION_PENDING")
        self.assertEqual(result["case_identity_status"], "NOT_YET_BOUND")

    def test_existing_case_is_continuation(self):
        result = classify_trade_case_state({
            "case_id": "CASE-20261216-01",
            "lifecycle": "Trial",
            "confirmed_at_beijing": "2026-12-16T14:32:02+08:00",
        })
        self.assertEqual(result["case_state"], "CASE_CONTINUATION")
        self.assertEqual(result["case_identity_status"], "BOUND")


if __name__ == "__main__":
    unittest.main()
