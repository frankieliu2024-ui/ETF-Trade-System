import unittest

from scripts.trade_cross_chain_contract import validate_trade_cross_chain


class TradeCrossChainContractTests(unittest.TestCase):
    def test_complete_trade_is_ready_for_downstream_consumers(self):
        event = {
            "event_id": "trade-1",
            "code": "159647",
            "side": "BUY",
            "quantity": 5400,
            "amount": 5011.2,
            "executed_at_beijing": "2026-12-16T14:32:02+08:00",
            "execution_status": "EXECUTED",
            "case_state": "CASE_OPEN_PENDING_FORMAL_REVIEW",
            "lifecycle_status": "ACTIVE_TRIAL",
            "fixed_ratio_baseline_status": "RESET_FROM_CONFIRMED_BUY",
        }
        result = validate_trade_cross_chain(event)
        self.assertEqual(result["cross_chain_status"], "READY_FOR_MARKET_SNAPSHOT_AND_FORMAL_DECISION")
        self.assertEqual(result["cross_chain_missing_fields"], [])

    def test_incomplete_trade_stays_pending(self):
        result = validate_trade_cross_chain({"event_id": "trade-1"})
        self.assertEqual(result["cross_chain_status"], "RECONCILIATION_PENDING")
        self.assertIn("code", result["cross_chain_missing_fields"])
        self.assertEqual(result["cross_chain_account_fact_status"], "TRADE_FACT_CONFIRMED_PENDING_FULL_ACCOUNT")


if __name__ == "__main__":
    unittest.main()
