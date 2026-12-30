from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from rebuild_etf_strategy_equity import replay  # noqa: E402
from sync_formal_files import build_dashboard_block, canonical_risk_identity  # noqa: E402
from build_state_context import build_holding_risk_reviews  # noqa: E402


class DashboardRiskProjectionTests(unittest.TestCase):
    def test_holding_risk_review_forces_robot_etf_exit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "data/state").mkdir(parents=True)
            (root / "data/state/fixed_ratio_position_metrics.json").write_text(
                '{"schema_version":2,"positions":{"159530":{"high_water_return_pct":5.59,"last_quantity":3700,"lifecycle_status":"ACTIVE"}}}',
                encoding="utf-8",
            )
            reviews = build_holding_risk_reviews(root, {"account_updated_at":"2026-12-28T14:44:00+08:00", "positions":[{
                "code":"159530","name":"机器人ETF易方达","quantity":3700,"cost":1.360,
                "current_price":1.344,"market_as_of_beijing":"2026-12-28T14:44:00+08:00",
                "market_quality_status":"PASS",
                "fixed_ratio_quote":{"eligible":True,"effective_as_of":"2026-12-28T14:44:00+08:00"}}]})
        self.assertEqual(len(reviews), 1)
        self.assertTrue(reviews[0]["fixed_ratio_triggered"])
        self.assertEqual(reviews[0]["forced_management_action"], "全部退出")
        self.assertAlmostEqual(reviews[0]["drawdown_pct"], 6.77, places=2)

    def test_holding_risk_review_does_not_turn_missing_quote_into_no_trigger(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "data/state").mkdir(parents=True)
            reviews = build_holding_risk_reviews(root, {"account_updated_at":"2026-12-28T14:44:00+08:00", "positions":[{
                "code":"159930","name":"能源ETF汇添富","quantity":2900,"cost":1.735,
                "current_price":None,"market_as_of_beijing":"","market_quality_status":""}]})
        self.assertEqual(len(reviews), 1)
        self.assertIsNone(reviews[0]["current_return_pct"])
        self.assertIsNone(reviews[0]["drawdown_pct"])
        self.assertFalse(reviews[0]["fixed_ratio_triggered"])
        self.assertEqual(reviews[0]["quote_quality"], "")

    def test_account_and_formal_risk_keep_independent_provenance(self):
        account = {
            "updated_at": "2026-09-14T16:43:00+08:00",
            "source": "BROKER_SCREENSHOT",
            "positions": [],
            "total_asset": 100000,
            "stock_market_value": 0,
            "cash": 100000,
            "deployable_cash": 100000,
            "holding_pnl": 0,
            "daily_pnl": 0,
            "daily_pnl_pct": 0,
            "trades": [],
        }
        equity = {
            "replay_cutoff": "2026-09-15",
            "summary": {
                "current_strategy_return_pct_gross": -10.3852,
                "trade_fact_count": 32,
                "unknown_fee_flag": False,
            },
            "trades": [],
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config/market").mkdir(parents=True)
            (root / "config/market/etf_monitor_universe.json").write_text(
                '{"objects":[{"code":"588000","name":"科创50ETF"}]}',
                encoding="utf-8",
            )
            (root / "events/trades").mkdir(parents=True)
            block = build_dashboard_block(account, equity, "", root)
        self.assertIn("账户事实更新时间：2026-09-14T16:43:00+08:00", block)
        self.assertIn("账户事实来源：BROKER_SCREENSHOT", block)
        self.assertNotIn("ETF策略风险as-of", block)
        self.assertNotIn("ETF策略风险来源", block)
        self.assertIn("ETF策略风险率|约-10.3852%（Gross）", block)

    def test_formal_risk_identity_is_canonical_equity_identity(self):
        identity = canonical_risk_identity({
            "replay_cutoff": "2026-09-15",
            "summary": {"trade_fact_count": 32},
        })
        self.assertEqual(identity["replay_cutoff"], "2026-09-15")
        self.assertEqual(identity["trade_fact_count"], 32)
        self.assertEqual(
            identity["source"],
            "data/state/etf_strategy_equity.json::summary.current_strategy_return_pct_gross",
        )

    def test_issue_656_fresh_canonical_replay_matches_broker_etf_positions(self):
        """Tier-3 regression: validate the fresh replay output, not stale persisted rows.

        PR candidate acceptance invokes this test only inside its disposable copy
        after durable ingress replay.  The canonical replay producer remains
        side-effect free; this test proves what it would publish after merge.
        """
        candidate = replay(ROOT)
        self.assertGreaterEqual(candidate["summary"]["trade_fact_count"], 33)
        positions = candidate["series"][-1]["positions"]
        actual = {
            code: int(round(float((positions.get(code) or {}).get("quantity") or 0)))
            for code in ("159781", "159941", "513180", "561980", "588000")
        }
        self.assertEqual(
            actual,
            {
                "159781": 19500,
                "159941": 12200,
                "513180": 0,
                "561980": 28900,
                "588000": 14100,
            },
        )


if __name__ == "__main__":
    unittest.main()
