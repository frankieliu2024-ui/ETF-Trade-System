from __future__ import annotations

import json
import tempfile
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
        audit = result["history_validation_audit_summary"]
        self.assertEqual(audit["attempted"], audit["accepted"] + audit["rejected"] + audit["other_review_only"])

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

    def test_economic_product_evidence_is_narrow_and_preserves_holdings(self):
        root = Path(__file__).resolve().parents[1]
        rows = [
            {**spot("511360", 0.015, r60=2), "name": "短融ETF海富通"},
            {**spot("511090", 0.8, r60=3), "name": "30年国债ETF"},
            {**spot("159788", 6.5), "name": "港股通100ETF易方达"},
            {**spot("513130", 1.8, r60=8), "name": "正常跨境ETF"},
        ]
        histories = {row["code"]: history(70, slope=0.01) for row in rows}
        options = dict(market_date="2026-12-25", required_history_end_date="2026-12-24",
                       managed_codes=set(), spot_rows=rows, history_by_code=histories)
        result = discovery.discover_formal_candidates(root, **options)
        audit = {row["code"]: row["status"] for row in result["product_evidence_audit"]}
        self.assertEqual(audit, {"511360": "CARRY_WITHOUT_INDEPENDENT_SWING_EVIDENCE",
                                 "159788": "LOCAL_PRICE_ONLY_UNDERLYING_UNCONFIRMED"})
        self.assertNotIn("511360", {row["code"] for row in result["history_validation_audit"]})
        self.assertNotIn("159788", {row["code"] for row in result["candidates"]})
        candidates = {row["code"]: row for row in result["candidates"]}
        self.assertIn("511090", candidates)
        self.assertEqual(candidates["513130"]["default_recommendation"], "BUY")
        self.assertEqual(rows[2]["change_pct"], 6.5)

        held = discovery.discover_formal_candidates(root, **options, held_codes={"511360", "159788"})
        reviews = {row["code"]: row for row in held["holding_reviews"]}
        self.assertEqual(set(reviews), {"511360", "159788"})
        self.assertTrue(all(row["sell_conclusion"] == "NO_SELL_CONCLUSION" for row in reviews.values()))
        self.assertTrue(all(row["holding_review_preserved"] for row in held["product_evidence_audit"]))

    def test_dated_cross_market_event_keeps_independent_history_observation_only(self):
        root = Path(__file__).resolve().parents[1]
        row = {**spot("159788", 6.5, r60=8.0), "name": "港股通100ETF易方达"}
        options = dict(required_history_end_date="2026-12-24", managed_codes=set(),
                       spot_rows=[row], history_by_code={"159788": history(70, slope=0.01)})
        restricted = discovery.discover_formal_candidates(root, market_date="2026-12-25", **options)["candidates"][0]
        self.assertEqual(restricted["discovery_spot"]["change_pct"], 6.5)
        self.assertIsNone(restricted["default_recommendation"])
        self.assertEqual(restricted["recommendation_status"], "OBSERVATION_ONLY")
        self.assertNotIn("NEW_RELATIVE_DIVERGENCE", restricted["information_classes"])
        ordinary = discovery.discover_formal_candidates(root, market_date="2026-12-28", **options)["candidates"][0]
        self.assertEqual(ordinary["default_recommendation"], "BUY")
        self.assertNotIn("price_evidence", ordinary)

    def test_short_financing_with_verifiable_independent_hypothesis_retains_eligibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config/market/market_monitor_config.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(json.dumps({"discovery_product_evidence": {"products": {"511360": {
                "economic_exposure": "SHORT_FINANCING_CARRY", "source": "broker-fixture://product",
                "independent_swing_evidence": {"market_date": "2026-12-25", "source": "broker-fixture://spread",
                                               "hypothesis": "independent spread repricing", "falsifier": "spread normalizes"},
            }}}}), encoding="utf-8")
            result = discovery.discover_formal_candidates(
                root, market_date="2026-12-25", required_history_end_date="2026-12-24", managed_codes=set(),
                spot_rows=[spot("511360", 0.8, r60=3)], history_by_code={"511360": history(70, slope=0.01)},
            )
            self.assertEqual(result["candidates"][0]["code"], "511360")
            self.assertEqual(result["product_evidence_audit"], [])

    def test_dated_economic_review_filters_only_confirmed_carry_cases_before_history(self):
        root = Path(__file__).resolve().parents[1]
        rows = [
            {**spot("511160", -0.0039, r60=0.5464), "name": "国债ETF东财"},
            {**spot("159600", 0.0705, r60=0.0284), "name": "科创债ETF嘉实"},
            {**spot("511130", 0.446, r60=3.9596), "name": "30年国债ETF博时"},
            {**spot("511270", 0.0283, r60=2.0), "name": "10年地方债ETF海富通"},
        ]
        histories = {r["code"]: history(70, slope=.01) for r in rows}
        # Explicit dated economic review is not a retroactive asset-class ban.
        products = json.loads((root / "config/market/market_monitor_config.json").read_text())["discovery_product_evidence"]["products"]
        self.assertTrue(discovery._opportunity_eligible(discovery._apply_discovery_product_evidence(rows[0], products, "2026-12-29")))
        results = discovery.discover_formal_candidates(
            root, market_date="2026-12-30", required_history_end_date="2026-12-29",
            managed_codes=set(), spot_rows=rows, history_by_code=histories)
        audit = {row["code"]: row for row in results["product_evidence_audit"]}
        tried = {row["code"] for row in results["history_validation_audit"]}
        self.assertEqual(set(audit), {"511160", "159600"})
        self.assertTrue(all(row["status"] == "CARRY_WITHOUT_INDEPENDENT_SWING_EVIDENCE" for row in audit.values()))
        self.assertTrue(all(row["economic_swing_review"]["basis"] for row in audit.values()))
        self.assertEqual(tried, {"511130", "511270"})
        held = discovery.discover_formal_candidates(
            root, market_date="2026-12-30", required_history_end_date="2026-12-29",
            managed_codes=set(), held_codes={"511160", "159600"}, spot_rows=rows, history_by_code=histories)
        self.assertEqual({row["code"] for row in held["holding_reviews"]}, {"511160", "159600"})
        self.assertTrue(all(r["holding_review_preserved"] for r in held["product_evidence_audit"]))

    def test_reviewed_economic_exposure_reenters_only_with_current_independent_evidence(self):
        root = Path(__file__).resolve().parents[1]
        source = json.loads((root / "config/market/market_monitor_config.json").read_text())["discovery_product_evidence"]["products"]["511160"]
        row = spot("511160", 0.8, r60=3)
        good = {"market_date": "2026-12-30", "source": "fixture://verified-yield-curve",
                "hypothesis": "independent term-structure repricing", "falsifier": "curve reverts"}
        for evidence, expected in [({**good, "market_date": "2026-12-29"}, False),
                                   ({**good, "falsifier": ""}, False), (good, True)]:
            result = discovery._apply_discovery_product_evidence(row, {"511160": {**source, "independent_swing_evidence": evidence}}, "2026-12-30")
            self.assertEqual(discovery._opportunity_eligible(result), expected)
            if expected:
                self.assertEqual(result["_economic_opportunity_evidence"]["independent_swing_evidence"], good)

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
