from __future__ import annotations

import hashlib
import unittest
from unittest.mock import patch
from pathlib import Path

from scripts import formal_etf_opportunity_discovery as discovery
from scripts import state_manager


def history(code_shift: float = 0.0) -> list[dict]:
    rows = []
    for i in range(70):
        close = 1.0 + code_shift + i * 0.004
        rows.append({
            "date": f"2026-{6 + (i // 28):02d}-{1 + (i % 28):02d}",
            "open": close * 0.998,
            "close": close,
            "high": close * 1.003,
            "low": close * 0.997,
            "volume": 1_000_000,
            "amount": 30_000_000 + i * 1000,
        })
    return rows


class FormalEtfOpportunityDiscoveryTest(unittest.TestCase):
    def test_managed_etf_keeps_identity_overlay_when_discovered(self) -> None:
        spot = [{
            "code": "510300", "name": "300ETF", "market_id": 1, "price": 4.2,
            "change_pct": 1.0, "amount": 100_000_000, "volume_ratio": 1.2,
            "return_60d_pct": 10.0, "return_ytd_pct": 15.0,
        }]
        result = discovery.discover_formal_candidates(
            Path("."), market_date="2026-09-19", required_history_end_date="2026-09-18", managed_codes={"510300"},
            spot_rows=spot, history_by_code={"510300": history()},
        )
        self.assertEqual(result["managed_excluded_count"], 0)
        self.assertEqual(result["candidates"][0]["management_identity"], "MANAGED")

    def test_out_of_pool_candidate_gets_evaluation_not_trade_permission(self) -> None:
        spot = [{
            "code": "588080", "name": "科创50ETF易方达", "market_id": 1, "price": 1.4,
            "change_pct": 1.2, "amount": 120_000_000, "volume_ratio": 1.1,
            "return_60d_pct": 12.0, "return_ytd_pct": 20.0,
        }]
        result = discovery.discover_formal_candidates(
            Path("."), market_date="2026-09-19", required_history_end_date="2026-09-18", managed_codes=set(),
            spot_rows=spot, history_by_code={"588080": history()},
        )
        self.assertEqual(result["candidate_count"], 1)
        item = result["candidates"][0]
        self.assertEqual(item["category"], "OBSERVATION_EVALUATION_INPUT")
        self.assertEqual(item["eligibility"], "OBSERVATION_FULL_EVALUATION")
        self.assertIsNone(item["management_identity"])
        self.assertFalse(item["auto_promote_to_observation"])
        self.assertFalse(item["trial_confirm_permission"])
        self.assertIsNone(item["trade_signal"])

    def test_discovery_uses_interpretable_states_not_hidden_score(self) -> None:
        states = discovery.classify_states(history())
        self.assertTrue(any(x["state"] == "PERSISTENT_TREND" for x in states))
        result = discovery.discover_formal_candidates(
            Path("."),
            market_date="2026-09-19", required_history_end_date="2026-09-18",
            managed_codes=set(),
            spot_rows=[{
                "code": "588080", "name": "科创50ETF易方达", "market_id": 1, "price": 1.4,
                "change_pct": 1.0, "amount": 100_000_000, "volume_ratio": 1.0,
                "return_60d_pct": 10.0, "return_ytd_pct": 12.0,
            }],
            history_by_code={"588080": history()},
        )
        self.assertTrue(result["selection_contract"]["no_hidden_score"])
        self.assertTrue(result["selection_contract"]["no_gain_ranking"])
        self.assertNotIn("score", result["candidates"][0])


    def test_discovery_quote_is_not_treated_as_formal_quote(self) -> None:
        formal = {"status": "READY", "coverage_status": "COMPLETE", "candidates": [{
            "code": "588080", "name": "科创50ETF易方达",
            "discovery_spot": {"price": 1.4},
            "historical_context": {"status": "READY"},
        }]}
        routed = discovery.attach_formal_quotes(formal, {"quotes": [{
            "symbol": "588080", "latest_price": 1.401, "quality_status": "PASS", "source": "tencent_qq",
        }]})
        item = routed["candidates"][0]
        self.assertEqual(item["formal_quote_status"], "READY")
        self.assertEqual(item["formal_quote"]["source"], "tencent_qq")
        self.assertNotEqual(item["formal_quote"]["latest_price"], item["discovery_spot"]["price"])

    def test_capital_comparison_keeps_discovery_eligibility_only(self) -> None:
        base = {
            "comparison_universe": [{"code": None, "category": "CASH"}],
            "ordered_candidates": [{"code": None, "category": "CASH"}],
            "next_unit_capital_use": "old",
        }
        formal = {"status": "READY", "coverage_status": "COMPLETE", "candidates": [{
            "code": "588080", "name": "科创50ETF易方达", "display_name": "科创50ETF易方达（588080）",
            "historical_context": {"status": "READY"}, "formal_quote": {"latest_price": 1.4}, "formal_quote_status": "READY",
            "comparison_basis": ["历史结构", "当前结构"],
        }]}
        out = state_manager._extend_capital_comparison_with_discovery(base, formal)
        self.assertEqual(out["comparison_universe"], base["comparison_universe"])
        self.assertEqual(out["observation_eligibility_inputs"][0]["code"], "588080")
        self.assertEqual(out["formal_discovery_ingress_status"], "FORMAL_EVALUATION_INPUT")

    def test_existing_managed_object_is_not_duplicated_in_capital_comparison(self) -> None:
        base = {
            "comparison_universe": [{"code": "588080", "category": "OBSERVED_ETF"}],
            "ordered_candidates": [{"code": "588080", "category": "OBSERVED_ETF"}],
        }
        formal = {"coverage_status": "COMPLETE", "candidates": [{"code": "588080", "historical_context": {"status": "READY"}}]}
        out = state_manager._extend_capital_comparison_with_discovery(base, formal)
        self.assertEqual(len(out["comparison_universe"]), 1)
        self.assertEqual(out["comparison_universe"][0]["category"], "OBSERVED_ETF")

    def test_partial_discovery_does_not_enter_formal_capital_competition(self) -> None:
        base = {
            "comparison_universe": [{"code": None, "category": "CASH"}],
            "ordered_candidates": [{"code": None, "category": "CASH"}],
        }
        formal = {
            "status": "DEGRADED", "coverage_status": "PARTIAL",
            "candidates": [{"code": "588080", "historical_context": {"status": "READY"}, "formal_quote_status": "READY"}],
        }
        out = state_manager._extend_capital_comparison_with_discovery(base, formal)
        self.assertEqual(out["comparison_universe"], base["comparison_universe"])
        self.assertTrue(out["formal_discovery_included"])
        self.assertEqual(out["formal_discovery_ingress_status"], "FORMAL_EVALUATION_INPUT")


ROOT = Path(__file__).resolve().parents[1]
DAY, END = "2026-12-24", "2026-12-23"


class PullbackValidationTests(unittest.TestCase):
    def setUp(self):
        self.dates = discovery._pullback_history_dates(ROOT, DAY, END)
        self.assertEqual(len(self.dates), discovery.MIN_HISTORY)
        self.history = []
        for i, date in enumerate(self.dates):
            close = 1 + i / 1000
            self.history.append({
                "date": date, "close": close, "low": close - .01,
                "volume": 20_000_000, "amount": 20_000_000, "_provider": "tencent_qq_history",
            })
        self.pullback = {"code": "159930", "name": "能源ETF", "market_id": 0,
                         "price": 1.062, "prev_close": 1.064, "low": 1.06, "change_pct": -.19,
                         "amount": 20_000_000, "provider_timestamp": DAY + "T15:00:00+08:00"}

    def proof(self, row=None, bars=None):
        return discovery._continuation_pullback_evidence(
            self.pullback if row is None else row, self.history if bars is None else bars, DAY, self.dates,
        )

    def test_proof_uses_last_completed_session_never_current_price(self):
        proof = self.proof(bars=self.history + [{"date": DAY, "close": 25}])
        self.assertAlmostEqual(proof["completed_return_60d_pct"], (1.064 / 1.004 - 1) * 100)
        self.assertEqual(proof["history_through"], END)
        self.assertEqual(proof["return_start_date"], self.dates[-61])
        self.assertEqual(discovery._pullback_history_dates(ROOT, DAY, DAY), [])

    def test_inadequate_or_conflicting_evidence_does_not_open_route(self):
        for changes in ({"low": 1.0}, {"change_pct": 0}, {"amount": 50}, {"prev_close": 1.07},
                        {"provider_timestamp": END + "T15:00:00+08:00"}, {"_pullback_quote_timestamp": None},
                        {"_product_evidence_guard": {"status": "LOCAL_PRICE_ONLY_UNDERLYING_UNCONFIRMED"}},
                        {"_product_evidence_guard": {"status": "CARRY_WITHOUT_INDEPENDENT_SWING_EVIDENCE"}},
                        {"return_60d_pct": -3.0}, {"return_60d_pct": 0}):
            with self.subTest(changes=changes):
                self.assertIsNone(self.proof(row={**self.pullback, **changes}))
        for bars in (self.history[:24] + self.history[25:],
                     self.history[:24] + [self.history[24]] + self.history[24:],
                     self.history[:-1] + [{**self.history[-1], "_provider": "eastmoney_push2his"}],
                     self.history[:-1] + [{**self.history[-1], "close": float("nan")}],
                     self.history[:4] + [{**self.history[4], "close": 1.09}] + self.history[5:],
                     self.history[:-5] + [{**bar, "amount": 10} for bar in self.history[-5:]]):
            self.assertIsNone(self.proof(bars=bars))

    def fixture_queue(self):
        lanes = ("RECOVERY", "CONTINUATION", "ROTATION_DIFFUSION", "RELATIVE_DIVERGENCE", "STRUCTURAL_CHANGE")
        def key(code):
            return hashlib.sha256(f"{DAY}|10|CONTINUATION_VALIDATION_ONLY|{code}".encode()).hexdigest()
        incumbent = max((str(i) for i in range(510100, 510900)), key=key)
        queue = [
            {"code": incumbent if i == 1 else str(520100 + i), "name": f"样例{i}ETF",
             "_validation_competition_lane": lanes[i % 5] if i < 5 else "BASELINE_EXPLORATION",
             "_queue_position": i + 1, "_unified_opportunity_rank": i + 1}
            for i in range(12)
        ]
        queue.append({**self.pullback, "_validation_competition_lane": "BASELINE_EXPLORATION",
                      "_queue_position": 13, "_unified_opportunity_rank": 13})
        return queue

    def test_swap_only_existing_continuation_seat_and_keep_holding_out(self):
        queue = self.fixture_queue()
        hist = {self.pullback["code"]: self.history}
        with patch.object(discovery, "_exposure_key", side_effect=lambda r: r["code"]):
            current = discovery._compete_for_continuation_seats(queue, hist, set(), DAY, 10, self.dates)
            self.assertEqual(discovery._compete_for_continuation_seats(queue, hist, {"159930"}, DAY, 10, self.dates), queue)
        self.assertEqual(current[1]["code"], "159930")
        self.assertEqual(current[1]["_pullback_displaced_code"], queue[1]["code"])
        self.assertEqual(current[-1]["code"], queue[1]["code"])
        self.assertEqual(current[1]["_queue_position"], 2)
        self.assertEqual(current[:1] + current[2:-1], queue[:1] + queue[2:-1])
        self.assertEqual(sorted(row["code"] for row in current), sorted(row["code"] for row in queue))

    def test_discovery_reuses_existing_gate_without_fabricating_spot_return_or_permissions(self):
        queue = self.fixture_queue()
        histories = {row["code"]: self.history for row in queue}
        supplied = {**self.pullback, "return_60d_pct": 8.25}
        for lead, expected in ((self.pullback, None), (supplied, 8.25)):
            with self.subTest(spot_return=expected):
                queue[-1] = {**queue[-1], **lead}
                with patch.object(discovery, "_bounded_prefilter", return_value=queue), patch.object(discovery, "_exposure_key", side_effect=lambda r: r["code"]):
                    result = discovery.discover_formal_candidates(
                        ROOT, market_date=DAY, required_history_end_date=END, managed_codes=set(),
                        spot_rows=queue, history_by_code=histories, pulse_rotation_slot=10,
                    )
                item = next(x for x in result["candidates"] if x["code"] == "159930")
                self.assertEqual(item["opportunity_path"], "TREND_CONTINUATION")
                self.assertEqual(item["discovery_spot"]["return_60d_pct"], expected)
                self.assertEqual("completed_return_60d_evidence" in item["admission_basis"], expected is None)
                self.assertFalse(item["trial_confirm_permission"])
                self.assertIsNone(item["trade_signal"])
                self.assertEqual(result["opportunity_history_success_budget"], 12)


class CandidateAdmissionTierAlignmentTests(unittest.TestCase):
    def test_sort_and_audit_reuse_formal_admission_without_expanding_qualification(self):
        market_date, end_date = "2026-09-19", "2026-09-18"
        specs = {
            # A repair and A continuation can both simultaneously be EARLY leads.
            "510001": (["NEW_RELATIVE_DIVERGENCE", "STRUCTURAL_CHANGE"], None, ["TREND_CHANGE"]),
            "510002": (["ACTIVE_CONTINUATION", "STRUCTURAL_CHANGE"], 10, ["PERSISTENT_TREND"]),
            # Valid early observation, ranked earlier in the validation queue.
            "510003": (["STRUCTURAL_CHANGE"], None, ["PERSISTENT_TREND"]),
            # A short-term change alone has never passed the independent evidence gate.
            "510004": (["NEW_RELATIVE_DIVERGENCE"], None, ["SHORT_TERM_CHANGE"]),
            # Positive 60-day returns alone do not establish a state.
            "510005": (["NEW_RELATIVE_DIVERGENCE"], 10, []),
        }
        observations, histories = {}, {}
        for code, (classes, r60, states) in specs.items():
            observations[code] = {
                "code": code, "name": code + "ETF", "market_id": 1, "price": 1.3,
                "change_pct": 1, "amount": 30_000_000, "return_60d_pct": r60,
                "_discovery_information_classes": classes,
            }
            histories[code] = [{**bar, "_fixture_states": states} for bar in history()]
        order = ("510003", "510001", "510002", "510004", "510005")
        lanes = ("STRUCTURAL_CHANGE", "RELATIVE_DIVERGENCE", "CONTINUATION", "RELATIVE_DIVERGENCE", "RELATIVE_DIVERGENCE")
        queue = [
            {**observations[code], "_queue_position": i, "_validation_competition_lane": lane}
            for i, (code, lane) in enumerate(zip(order, lanes), 1)
        ]

        def states_for_fixture(bars):
            return [{"state": state, "evidence": {}} for state in bars[0]["_fixture_states"]]

        with patch.object(discovery, "classify_states", side_effect=states_for_fixture), patch.object(
            discovery, "_bounded_prefilter", return_value=queue,
        ):
            packet = discovery.discover_formal_candidates(
                ROOT, market_date=market_date, required_history_end_date=end_date,
                managed_codes=set(), spot_rows=list(observations.values()), history_by_code=histories,
            )

        self.assertEqual([x["code"] for x in packet["candidates"]], ["510001", "510002", "510003"])
        for item, (tier, route) in zip(packet["candidates"], [
            ("QUALIFIED", "STRUCTURAL_REPAIR_RELATIVE_DIVERGENCE"),
            ("QUALIFIED", "TREND_CONTINUATION"),
            ("EARLY", "EARLY_OBSERVATION"),
        ]):
            self.assertEqual(item["candidate_selection_tier"], tier)
            self.assertEqual(item["opportunity_path"], route)
            self.assertFalse(item["trial_confirm_permission"])
            self.assertIsNone(item["trade_signal"])
        self.assertIsNone(packet["candidates"][2]["default_recommendation"])
        audits = {item["code"]: item for item in packet["history_validation_audit"]}
        for code in ("510001", "510002"):
            self.assertEqual(audits[code]["gate_status"], "ACCEPTED_FULL_HISTORY_CANDIDATE")
            self.assertEqual(audits[code]["rejection_reasons"], [])
        self.assertEqual(audits["510003"]["gate_status"], "ACCEPTED_EARLY_OBSERVATION_INPUT")
        self.assertEqual(audits["510004"]["gate_status"], "REJECTED_CURRENT_SIGNAL_ONLY")
        self.assertEqual(audits["510005"]["rejection_reasons"], ["no_trend_continuation_or_repair_route"])


if __name__ == "__main__":
    unittest.main()
