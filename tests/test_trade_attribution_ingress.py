import unittest

from scripts.process_state_sync_request import _request_trade_events, execution_attribution
from scripts.trade_cross_chain_contract import (
    is_confirmed_independent_trade,
    merge_trade_reference_evidence,
)


class TradeAttributionIngressTests(unittest.TestCase):
    def fill(self, **extra):
        return {
            "event_id": "broker-test-1", "code": "159613", "side": "BUY",
            "quantity": 5400, "price": 0.928,
            "executed_at_beijing": "2026-12-31T14:38:49+08:00",
            **extra,
        }

    def test_duplicate_envelopes_preserve_explicit_reference(self):
        bare = self.fill()
        evidence = self.fill(decision_reference="【ETF正式决策】2026-12-31 14:32 正式判断")
        result = _request_trade_events({
            "trade_events": [bare], "account_fact": {"confirmed_trades": [evidence]}
        })
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["decision_reference"], evidence["decision_reference"])
        self.assertNotIn("decision_reference", bare)

    def test_conflicting_same_field_is_not_silently_discarded(self):
        with self.assertRaisesRegex(ValueError, "conflicting broker trade attribution"):
            _request_trade_events({
                "trade_events": [self.fill(decision_reference="2026-12-31 14:32")],
                "account_fact": {"confirmed_trades": [
                    self.fill(decision_reference="2026-12-31 13:25")
                ]},
            })

    def test_distinct_fills_do_not_share_reference(self):
        result = _request_trade_events({
            "trade_events": [self.fill()],
            "account_fact": {"confirmed_trades": [
                self.fill(quantity=5000, decision_reference="2026-12-31 14:32")
            ]},
        })
        self.assertEqual(len(result), 2)
        self.assertNotIn("decision_reference", result[0])

    def test_missing_reference_is_not_an_independent_trade(self):
        fill = self.fill()
        self.assertFalse(is_confirmed_independent_trade(fill))
        self.assertEqual(execution_attribution(fill, "")["status"], "PENDING_DECISION_REFERENCE")

    def test_independence_requires_explicit_evidence_and_no_reference(self):
        fill = self.fill(decision_attribution_basis="USER_CONFIRMED_INDEPENDENT",
                         decision_attribution_evidence="User confirmed independent trade")
        self.assertTrue(is_confirmed_independent_trade(fill))
        self.assertEqual(execution_attribution(fill, "")["status"], "NO_LINKED_DECISION")
        self.assertFalse(is_confirmed_independent_trade({**fill, "decision_reference": "2026-12-31 14:32"}))
        self.assertFalse(is_confirmed_independent_trade({**fill, "decision_attribution_evidence": ""}))

    def test_merge_is_idempotent(self):
        fill = self.fill(decision_reference="2026-12-31 14:32")
        self.assertEqual(merge_trade_reference_evidence(fill, fill), fill)


if __name__ == "__main__":
    unittest.main()
