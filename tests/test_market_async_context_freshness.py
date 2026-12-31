from __future__ import annotations

import unittest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from scripts import check_system_consistency
from scripts import check_system_consistency_core


class AsyncContextFreshnessContractTest(unittest.TestCase):
    def _report(self) -> dict:
        return {
            "status": "FAIL",
            "hard_error_count": 1,
            "warning_count": 0,
            "errors": ["dynamic_freshness:query_decision_aligned: query=STALE decision=FRESH"],
            "warnings": [],
            "checks": [
                {
                    "name": "dynamic_freshness:query_recalculated",
                    "status": "PASS",
                    "detail": "declared=STALE expected=STALE age_seconds=3193",
                },
                {
                    "name": "dynamic_freshness:decision_recalculated",
                    "status": "PASS",
                    "detail": "declared=FRESH expected=FRESH age_seconds=20",
                },
                {
                    "name": "dynamic_freshness:query_decision_aligned",
                    "status": "FAIL",
                    "detail": "query=STALE decision=FRESH",
                },
                {
                    "name": "decision:query_decision_current_aligned",
                    "status": "PASS",
                    "detail": "query=data/market/snapshots/2026-09-10_112909.json decision=data/market/snapshots/2026-09-10_112909.json",
                },
            ],
        }

    def test_async_build_threshold_crossing_is_not_a_hard_conflict(self) -> None:
        report = self._report()
        check_system_consistency._normalize_async_context_freshness(report)
        target = next(
            item
            for item in report["checks"]
            if item["name"] == "dynamic_freshness:query_decision_aligned"
        )
        self.assertEqual(target["status"], "PASS")
        self.assertIn("asynchronous_build_clocks", target["detail"])
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["hard_error_count"], 0)

    def test_internal_freshness_error_remains_hard(self) -> None:
        report = self._report()
        query = next(
            item
            for item in report["checks"]
            if item["name"] == "dynamic_freshness:query_recalculated"
        )
        query["status"] = "FAIL"
        report["errors"].append(
            "dynamic_freshness:query_recalculated: declared=FRESH expected=STALE age_seconds=3193"
        )
        report["hard_error_count"] = 2
        check_system_consistency._normalize_async_context_freshness(report)
        target = next(
            item
            for item in report["checks"]
            if item["name"] == "dynamic_freshness:query_decision_aligned"
        )
        self.assertEqual(target["status"], "FAIL")
        self.assertTrue(
            any(
                str(error).startswith("dynamic_freshness:query_decision_aligned:")
                for error in report["errors"]
            )
        )

    def test_snapshot_identity_mismatch_remains_hard(self) -> None:
        report = self._report()
        aligned = next(
            item
            for item in report["checks"]
            if item["name"] == "decision:query_decision_current_aligned"
        )
        aligned["status"] = "FAIL"
        report["errors"].append(
            "decision:query_decision_current_aligned: query=snapshot-a decision=snapshot-b"
        )
        report["hard_error_count"] = 2
        check_system_consistency._normalize_async_context_freshness(report)
        target = next(
            item
            for item in report["checks"]
            if item["name"] == "dynamic_freshness:query_decision_aligned"
        )
        self.assertEqual(target["status"], "FAIL")


    def test_same_request_requires_exact_snapshot_binding(self) -> None:
        query = {
            "current": {"market_date": "2026-09-10", "latest_snapshot": "data/market/snapshots/2026-09-10_113000.json"},
            "decision_fact_pack": {"trigger": {"request_id": "formal-1"}},
        }
        decision = {
            "current": {"market_date": "2026-09-10", "latest_snapshot": "data/market/snapshots/2026-09-10_112000.json"},
            "request_id": "formal-1",
        }
        allowed, detail = check_system_consistency_core.request_bound_snapshot_alignment(query, decision)
        self.assertFalse(allowed)
        self.assertIn("request_snapshot_binding_mismatch=true", detail)
        report = self._report()
        snap = next(x for x in report["checks"] if x["name"] == "decision:query_decision_current_aligned")
        snap.update(status="FAIL", detail=detail)
        check_system_consistency._normalize_async_context_freshness(report)
        self.assertEqual(snap["status"], "FAIL")
        self.assertEqual(next(x for x in report["checks"] if x["name"] == "dynamic_freshness:query_decision_aligned")["status"], "FAIL")
        decision["current"] = dict(query["current"])
        self.assertTrue(check_system_consistency_core.request_bound_snapshot_alignment(query, decision)[0])

    def test_different_request_snapshot_mismatch_remains_blocked(self) -> None:
        query = {
            "current": {"market_date": "2026-09-10", "latest_snapshot": "data/market/snapshots/2026-09-10_113000.json"},
            "decision_fact_pack": {"trigger": {"request_id": "formal-new"}},
        }
        decision = {
            "current": {"market_date": "2026-09-10", "latest_snapshot": "data/market/snapshots/2026-09-10_112000.json"},
            "request_id": "formal-old",
        }
        allowed, _ = check_system_consistency_core.request_bound_snapshot_alignment(query, decision)
        self.assertFalse(allowed)

    def test_prior_day_query_is_independent_only_of_verified_current_unbound_decision(self):
        q = {"generated_at_beijing": "2026-12-30T13:40:59+08:00", "current": {
            "market_date": "2026-12-30", "latest_snapshot": "data/market/snapshots/2026-12-30_133449.json"}}
        d = {"current": {"market_date": "2026-12-31",
                         "latest_snapshot": "data/market/snapshots/2026-12-31_093555.json"}}
        current = dict(d["current"])
        self.assertTrue(check_system_consistency_core.historical_query_is_independent(q, d, current))
        for bad_q, bad_d, bad_current in (
            (q, {**d, "request_id": "active-1"}, current),
            (q, d, {**current, "latest_snapshot": "data/market/snapshots/2026-12-31_100000.json"}),
            ({**q, "generated_at_beijing": "2026-12-31T09:40:00+08:00"}, d, current),
            ({**q, "generated_at_beijing": ""}, d, current),
            ({**q, "current": {**q["current"], "latest_snapshot": ""}}, d, current),
            ({**q, "request_id": "one", "decision_fact_pack": {"trigger": {"request_id": "two"}}}, d, current),
        ):
            self.assertFalse(check_system_consistency_core.historical_query_is_independent(bad_q, bad_d, bad_current))

    def test_conflicting_or_missing_request_cannot_be_normalized_by_same_day_rollforward(self):
        q = {"current": {"market_date": "2026-12-31",
                         "latest_snapshot": "data/market/snapshots/2026-12-31_090000.json"},
             "request_id": "request-a"}
        d = {"current": {"market_date": "2026-12-31",
                         "latest_snapshot": "data/market/snapshots/2026-12-31_093000.json"},
             "request_id": "request-b"}
        for query in (q, {**q, "request_id": ""}):
            ok, detail = check_system_consistency_core.request_bound_snapshot_alignment(query, d)
            self.assertFalse(ok)
            self.assertIn("request_identity_conflict=true", detail)
            report = self._report()
            snap = next(x for x in report["checks"] if x["name"] == "decision:query_decision_current_aligned")
            snap.update(status="FAIL", detail=detail)
            check_system_consistency._normalize_async_context_freshness(report)
            self.assertEqual(snap["status"], "FAIL")
            self.assertEqual(next(x for x in report["checks"] if x["name"] == "dynamic_freshness:query_decision_aligned")["status"], "FAIL")


if __name__ == "__main__":
    unittest.main()
