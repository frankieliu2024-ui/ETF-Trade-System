import unittest
from scripts import formal_etf_opportunity_discovery as discovery


class LaneFairnessTests(unittest.TestCase):
    @staticmethod
    def tagged(code, family, *paths):
        return {"code": code, "name": family + "ETF",
                "_discovery_information_classes": list(paths)}

    def test_all_nonempty_active_lanes_compete_before_second_turn(self):
        rows = [
            self.tagged(f"510{i:03d}", f"独立{i}", "ACTIVE_CONTINUATION")
            for i in range(40)
        ]
        rows += [
            self.tagged("159001", "修复", "ACTIVE_RECOVERY"),
            self.tagged("159002", "回调", "ACTIVE_PULLBACK", "PERSISTENT_STRUCTURE"),
            self.tagged("159003", "启动", "ACTIVE_STARTUP"),
            self.tagged("159004", "扩散", "ACTIVE_ROTATION_DIFFUSION"),
            self.tagged("159005", "观察", "STRUCTURAL_CHANGE")
        ]
        expected = {"CONTINUATION", "RECOVERY", "PULLBACK", "STARTUP",
                    "ROTATION_DIFFUSION", "STRUCTURAL_CHANGE"}
        for slot in (100, 101, 102):
            queue = discovery._interleave_validation_rows(rows, "2026-12-30", slot)
            self.assertEqual({item["_validation_competition_lane"] for item in queue[:6]}, expected)
            self.assertEqual(len(queue), len(rows))
            self.assertEqual(len({item["code"] for item in queue}), len(rows))

    def test_no_repeated_exposure_if_an_independent_one_can_compete(self):
        rows = [
            self.tagged("510001", "同类", "ACTIVE_CONTINUATION"),
            self.tagged("510002", "同类", "ACTIVE_RECOVERY"),
            self.tagged("510003", "独立", "ACTIVE_CONTINUATION"),
            self.tagged("510004", "不同", "STRUCTURAL_CHANGE"),
            self.tagged("510005", "基准", "PERSISTENT_STRUCTURE"),
        ]
        queue = discovery._interleave_validation_rows(rows, "2026-12-30", None)
        self.assertEqual(len({discovery._exposure_key(x) for x in queue[:4]}), 4)
        self.assertEqual(set(x["code"] for x in queue), set(x["code"] for x in rows))

    def test_novelty_is_used_in_equal_class_not_inflating_budget_or_authority(self):
        rows = [self.tagged(f"510{i:03d}", f"独立{i}", "ACTIVE_CONTINUATION") for i in range(30)]
        novelty = {x["code"] for x in rows[18:]}
        queue = discovery._interleave_validation_rows(rows, "2026-12-30", 100, novelty)
        replay = discovery._interleave_validation_rows(rows, "2026-12-30", 100, novelty)
        self.assertEqual(queue, replay)
        self.assertEqual({x["code"] for x in queue[:12]}, novelty)
        self.assertFalse(any("trial_confirm_permission" in x for x in queue))
        self.assertEqual(len(queue), 30)

    def test_nonheld_validation_queue_excludes_invalid_price_or_liquidity(self):
        base = {"name": "科技ETF", "change_pct": 1, "price": 1, "amount": discovery.MIN_AMOUNT}
        rows = [
            {**base, "code": "510001"},
            {**base, "code": "510002", "price": 0},
            {**base, "code": "510003", "amount": discovery.MIN_AMOUNT-1},
            {**base, "code": "510004", "amount": None},
        ]
        queue = discovery._bounded_prefilter(rows, set(), "2026-12-30")
        self.assertEqual([x["code"] for x in queue], ["510001"])

    def test_failed_held_review_does_not_buy_thirteenth_opportunity_seat(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        base = {"price": 1, "amount": 50_000_000, "change_pct": 1.0,
                "return_60d_pct": 10.0, "market_id": 1}
        rows = [{**base, "code": f"510{i:03d}", "name": f"独立{i}ETF"} for i in range(20)]
        held = {"510000", "510001"}
        # Held 510000 history fails; 510001 and all non-held have known histories.
        history = [{"date": "2026-12-29", "close": 1, "amount": 50_000_000}]
        histories = {row["code"]: history for row in rows if row["code"] != "510000"}
        with TemporaryDirectory() as directory, patch.object(
            discovery, "fetch_daily_history", side_effect=RuntimeError("held history unavailable")
        ):
            result = discovery.discover_formal_candidates(
                Path(directory), market_date="2026-12-30", required_history_end_date="2026-12-29",
                managed_codes=set(), held_codes=held, spot_rows=rows, history_by_code=histories,
            )
        self.assertEqual(result["opportunity_history_success_budget"], 12)
        self.assertEqual(result["opportunity_history_succeeded_count"], 12)
        self.assertEqual(result["history_succeeded_count"], 13)
        self.assertEqual(result["history_attempted_count"], 14)
        self.assertEqual(result["fallback_validation_rounds"], 0)

    def test_stale_cache_cannot_supply_independent_current_path_features(self):
        row = {"code": "510001"}
        history = [{"date": f"2026-12-{day:02d}", "close": 1 + day/100}
                   for day in range(1, 27)]
        self.assertEqual(discovery._apply_cached_low_cost_history(row, history, "2026-12-29"), row)
        current = discovery._apply_cached_low_cost_history(row, history, "2026-12-26")
        self.assertEqual(current["_low_cost_history_status"], "CACHED")
