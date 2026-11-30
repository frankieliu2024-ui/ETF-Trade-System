from __future__ import annotations

import unittest
from pathlib import Path

from scripts import formal_etf_opportunity_discovery as discovery


def spot(code: str, change: float, *, r60: float = 0.0) -> dict:
    return {
        "code": code,
        "name": f"测试ETF{code}",
        "market_id": 1,
        "price": 1.0,
        "change_pct": change,
        "amount": 20_000_000.0,
        "volume_ratio": 1.2,
        "return_60d_pct": r60,
        "listing_date": "2026-01-01",
    }


def history(n: int, *, slope: float = 0.0) -> list[dict]:
    return [
        {
            "date": f"2026-{6 + i // 28:02d}-{1 + i % 28:02d}",
            "close": 1.0 + i * slope,
            "amount": 20_000_000.0,
            "volume": 20_000_000.0,
        }
        for i in range(n)
    ]


class DiscoveryAdmissionTests(unittest.TestCase):
    def test_single_day_relative_strength_is_only_a_lead(self):
        rows = [spot("510001", -1.0), spot("510002", -0.8), spot("510003", 3.0, r60=0.0)]
        result = discovery.discover_formal_candidates(
            Path("."),
            market_date="2026-11-30",
            managed_codes=set(),
            spot_rows=rows,
            history_by_code={code: history(70) for code in [x["code"] for x in rows]},
        )
        self.assertNotIn("510003", {item["code"] for item in result["candidates"]})

    def test_admitted_candidate_has_explicit_route_and_trend_evidence(self):
        rows = [spot("510001", -1.0), spot("510002", -0.8), spot("510003", 3.0, r60=8.0)]
        result = discovery.discover_formal_candidates(
            Path("."),
            market_date="2026-11-30",
            managed_codes=set(),
            spot_rows=rows,
            history_by_code={code: history(70, slope=0.01) for code in [x["code"] for x in rows]},
        )
        item = next(item for item in result["candidates"] if item["code"] == "510003")
        self.assertEqual(item["admission_basis"]["status"], "ADMITTED")
        self.assertIn(item["admission_basis"]["route"], {"TREND_CONTINUATION", "STRUCTURAL_REPAIR_RELATIVE_DIVERGENCE"})
        self.assertIn("volume_amount_trend", item["admission_basis"])

    def test_contracting_activity_does_not_admit_candidate(self):
        rows = [spot("510001", -1.0), spot("510002", -0.8), spot("510003", 3.0, r60=8.0)]
        rows_history = history(70, slope=0.01)
        for index, item in enumerate(rows_history):
            if index >= 50:
                item["amount"] = 5_000_000.0
                item["volume"] = 5_000_000.0
        result = discovery.discover_formal_candidates(
            Path("."),
            market_date="2026-11-30",
            managed_codes=set(),
            spot_rows=rows,
            history_by_code={code: rows_history if code == "510003" else history(70) for code in [x["code"] for x in rows]},
        )
        self.assertNotIn("510003", {item["code"] for item in result["candidates"]})


if __name__ == "__main__":
    unittest.main()
