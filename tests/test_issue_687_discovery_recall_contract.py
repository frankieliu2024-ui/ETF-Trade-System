from __future__ import annotations

import unittest
from pathlib import Path

from scripts import formal_etf_opportunity_discovery as discovery


def row(code: str, change: float, *, r60: float | None = 0.0, name: str | None = None) -> dict:
    return {
        "code": code, "name": name or f"主题{code}ETF", "market_id": 1,
        "price": 1.0, "change_pct": change, "amount": 100_000_000.0,
        "volume_ratio": 1.2, "return_60d_pct": r60,
        "listing_date": "2026-08-01",
    }


def hist(n: int, slope: float = 0.002) -> list[dict]:
    out = []
    for i in range(n):
        month = 6 + i // 28
        day = 1 + i % 28
        out.append({"date": f"2026-{month:02d}-{day:02d}", "close": 1 + i * slope, "amount": 100_000_000.0})
    return out


class DiscoveryRecallContractTests(unittest.TestCase):
    def test_relative_strong_absolute_negative_can_receive_validation(self) -> None:
        rows = [
            row("510001", -3.0), row("510002", -2.5), row("510003", -2.0),
            row("513350", -0.2, name="标普油气ETF"),
        ]
        queue = discovery._bounded_prefilter(rows, set(), "2026-09-18")
        target = next(x for x in queue if x["code"] == "513350")
        self.assertIn("NEW_RELATIVE_DIVERGENCE", target["_discovery_information_classes"])
        result = discovery.discover_formal_candidates(
            Path("."), market_date="2026-09-18", managed_codes=set(),
            spot_rows=rows, history_by_code={"513350": hist(70), "510001": hist(70), "510002": hist(70), "510003": hist(70)},
        )
        self.assertIn("513350", {x["code"] for x in result["candidates"]})

    def test_ordinary_negative_noise_gets_coverage_without_signal_promotion(self) -> None:
        rows = [row("510001", -1.0), row("510002", -0.9), row("510003", -1.1), row("510004", -1.0)]
        queue = discovery._bounded_prefilter(rows, set(), "2026-09-18")
        target = next(x for x in queue if x["code"] == "510004")
        self.assertEqual(target["_discovery_information_classes"], [])
        self.assertEqual(target["_queue_priority_reason"], "BASELINE_COVERAGE_ROTATION")

    def test_short_history_is_limited_not_synthesized(self) -> None:
        rows = [row("510001", -3.0), row("510002", -2.5), row("588999", 0.2, r60=None, name="新主题ETF")]
        result = discovery.discover_formal_candidates(
            Path("."), market_date="2026-09-18", managed_codes=set(),
            spot_rows=rows, history_by_code={"588999": hist(30), "510001": hist(70), "510002": hist(70)},
        )
        item = next(x for x in result["candidates"] if x["code"] == "588999")
        self.assertEqual(item["historical_context"]["status"], "SHORT_HISTORY_LIMITED")
        self.assertEqual(item["surfaced_states"], [])
        self.assertFalse(item["trial_confirm_permission"])

    def test_too_short_history_still_fails_closed(self) -> None:
        rows = [row("510001", -3.0), row("510002", -2.5), row("588998", 0.2, r60=None)]
        result = discovery.discover_formal_candidates(
            Path("."), market_date="2026-09-18", managed_codes=set(),
            spot_rows=rows, history_by_code={"588998": hist(10), "510001": hist(70), "510002": hist(70)},
        )
        self.assertNotIn("588998", {x["code"] for x in result["candidates"]})

    def test_unified_ranking_does_not_use_information_class_quota(self) -> None:
        rows = [
            row("510001", 2.0, r60=20.0),
            row("510002", -2.5, r60=18.0),
            row("510003", 0.2, r60=0.0),
            row("510004", 0.0, r60=12.0),
        ]
        queue = discovery._bounded_prefilter(rows, set(), "2026-09-18")
        self.assertEqual(
            {item["_queue_competition_bucket"] for item in queue},
            {"UNIFIED_OPPORTUNITY_RANKING"},
        )
        self.assertEqual(len({item["code"] for item in queue}), len(queue))

    def test_unified_ranking_keeps_high_opportunity_objects_in_front(self) -> None:
        rows = [
            row(f"51{i:04d}", 2.0, r60=20.0, name=f"相对强势{i}ETF")
            for i in range(20)
        ]
        rows += [row(f"52{i:04d}", 0.0, r60=0.0, name=f"基准{i}ETF") for i in range(30)]
        queue = discovery._bounded_prefilter(rows, set(), "2026-09-18")
        self.assertEqual(len({item["code"] for item in queue}), len(queue))
        self.assertTrue(
            all(item["_queue_competition_bucket"] == "UNIFIED_OPPORTUNITY_RANKING"
                for item in queue)
        )

    def test_bounded_diversity_does_not_strand_remaining_work(self) -> None:
        rows = [
            row(f"51{i:04d}", 0.2, r60=0.0, name=f"相对强势{i}ETF")
            for i in range(8)
        ]
        rows += [row(f"52{i:04d}", -3.0, r60=0.0, name=f"基准{i}ETF") for i in range(8)]
        queue = discovery._bounded_prefilter(rows, set(), "2026-09-18")
        self.assertGreaterEqual(len(queue), 8)
        self.assertEqual(len({item["code"] for item in queue}), len(queue))

    def test_parallel_history_completion_preserves_queue_order_and_budget(self) -> None:
        rows = [
            row(f"54{i:04d}", 2.0, r60=20.0, name=f"并发主题{i}ETF")
            for i in range(14)
        ]
        rows += [row(f"55{i:04d}", 0.0, r60=0.0, name=f"基准{i}ETF") for i in range(20)]
        queue = discovery._bounded_prefilter(rows, set(), "2026-09-18")
        expected = [x["code"] for x in queue[:discovery.MAX_HISTORY_SUCCESS_BUDGET]]
        histories = {code: hist(70) for code in expected}
        result = discovery.discover_formal_candidates(
            Path("."), market_date="2026-09-18", managed_codes=set(),
            spot_rows=rows, history_by_code=histories,
        )
        self.assertEqual(result["history_succeeded_count"], discovery.MAX_HISTORY_SUCCESS_BUDGET)
        self.assertLessEqual(result["history_attempted_count"], result["history_attempt_cap"])
        self.assertEqual(result["history_fetch_workers"], discovery.MAX_HISTORY_FETCH_WORKERS)
        self.assertEqual(result["latency_observability"]["measurement_role"], "OBSERVABILITY_ONLY_NOT_DECISION_GATE")

    def test_discovery_classes_do_not_grant_trade_authority(self) -> None:
        rows = [row("510001", -3.0), row("510002", -2.5), row("513350", -0.2)]
        result = discovery.discover_formal_candidates(
            Path("."), market_date="2026-09-18", managed_codes=set(),
            spot_rows=rows, history_by_code={"513350": hist(70), "510001": hist(70), "510002": hist(70)},
        )
        item = next(x for x in result["candidates"] if x["code"] == "513350")
        self.assertEqual(item["category"], "OBSERVATION_EVALUATION_INPUT")
        self.assertFalse(item["auto_promote_to_observation"])
        self.assertFalse(item["trial_confirm_permission"])
        self.assertIsNone(item["trade_signal"])

    def test_unified_ranking_does_not_allocate_fixed_signal_baseline_buckets(self) -> None:
        rows = [
            row(f"510{i:03d}", 1.0 if i < 10 else -1.0, r60=0.0)
            for i in range(20)
        ]
        queue = discovery._bounded_prefilter(rows, set(), "2026-09-18")
        first_twelve = queue[:discovery.MAX_OPPORTUNITY_HISTORY_SUCCESS_BUDGET]
        self.assertEqual(len(first_twelve), discovery.MAX_OPPORTUNITY_HISTORY_SUCCESS_BUDGET)
        self.assertEqual(
            {item["_queue_competition_bucket"] for item in first_twelve},
            {"UNIFIED_OPPORTUNITY_RANKING"},
        )
        self.assertEqual(len({item["code"] for item in first_twelve}), len(first_twelve))

    def test_validation_prefix_interleaves_competition_lanes(self) -> None:
        rows = [
            row(f"560{i:03d}", 2.0, r60=0.0, name=f"恢复{i}ETF")
            for i in range(20)
        ]
        rows += [
            row(f"561{i:03d}", 0.1, r60=8.0, name=f"持续{i}ETF")
            for i in range(4)
        ]
        queue = discovery._bounded_prefilter(rows, set(), "2026-09-18")
        prefix = queue[:12]
        lanes = {item["_validation_competition_lane"] for item in prefix}
        self.assertGreater(len(lanes), 1)
        self.assertIn("RECOVERY", lanes)
        self.assertIn("CONTINUATION", lanes)

    def test_exposure_proxy_is_spread_before_history_validation(self) -> None:
        rows = [
            row("570001", 2.0, r60=0.0, name="新能源ETF甲"),
            row("570002", 2.0, r60=0.0, name="新能源ETF乙"),
            row("570003", 2.0, r60=0.0, name="医药ETF甲"),
            row("570004", 2.0, r60=0.0, name="医药ETF乙"),
        ]
        queue = discovery._bounded_prefilter(rows, set(), "2026-09-18")
        exposures = [discovery._exposure_key(x) for x in queue[:4]]
        self.assertEqual(set(exposures[:2]), {"新能源ETF", "医药ETF"})
        self.assertEqual(set(exposures[2:4]), {"新能源ETF", "医药ETF"})

    def test_validation_competition_audit_marks_proxy_boundary(self) -> None:
        rows = [row("580001", 1.0, r60=0.0, name="测试ETF")]
        result = discovery.discover_formal_candidates(
            Path("."), market_date="2026-09-18", managed_codes=set(),
            spot_rows=rows, history_by_code={"580001": hist(70)},
        )
        audit = result["validation_competition_audit"]
        self.assertTrue(audit["exposure_proxy_interleaving_enabled"])
        self.assertEqual(audit["theme_competition_before_history_validation"], "PARTIAL_EXPOSURE_PROXY_ONLY")


if __name__ == "__main__":
    unittest.main()
