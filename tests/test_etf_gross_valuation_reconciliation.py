from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts.confirmed_trade_facts import canonical_etf_trade_facts
from scripts.rebuild_etf_strategy_equity import refresh_current_account_valuation_only


class GrossValuationReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.date = "2026-12-25"
        self.snapshot = "data/market/snapshots/example.json"
        self.position = {"code": "513630", "asset_type": "ETF", "quantity": 80}
        self.stock = {"code": "002300", "asset_type": "STOCK", "quantity": 100}
        self.write("config/market/etf_monitor_universe.json", {"objects": [{"code": "588000"}]})
        self.write("data/state/CURRENT.json", {"latest_snapshot": self.snapshot, "market_date": self.date})
        self.write(self.snapshot, {"market_date": self.date, "quality_status": "PASS",
                   "rows": [{"symbol": "513630", "close": 1.6, "quality_status": "PASS"}]})
        self.write("data/state/account_fact.json", {"cash": 5, "positions": [self.position, self.stock]})
        self.write("data/state/etf_strategy_equity.json", {"summary": {"trade_fact_count": 0}, "trades": [],
                   "series": [{"date": "2026-12-23", "cash": 100,
                               "strategy_equity_gross": 100, "drawdown_pct": -99.95,
                               "quality_status": "CURRENT_ACCOUNT_SNAPSHOT"}]})

    def write(self, path, obj):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(obj), encoding="utf-8")
        return p

    def fill(self, event_id, day, code, side, qty, price, **other):
        self.write(f"events/trades/{event_id}.json", {
            "event_id": event_id, "executed_at_beijing": f"{day}T14:00:00+08:00",
            "code": code, "side": side, "quantity": qty, "price": price,
            "execution_status": "EXECUTED", **other,
        })

    def fills(self):
        self.fill("buy", "2026-12-21", "513630", "BUY", 100, 1.5,
                  asset_type="ETF", fee_status="CONFIRMED", fee_amount=5)
        self.fill("sell-alias", "2026-12-22", "513630", "SELL", 20, 1.7, name="香港红利")
        self.fill("stock", "2026-12-22", "002300", "BUY", 100, 10, asset_type="STOCK")
        self.fill("future", "2026-12-28", "513630", "BUY", 100, 1.1, asset_type="ETF")

    def test_current_gross_uses_confirmed_fills_and_broker_quantity_not_watchlist_or_broker_cash(self):
        self.fills()
        state_path = self.root / "data/state/etf_strategy_equity.json"
        persisted = state_path.read_bytes()
        state = refresh_current_account_valuation_only(self.root)
        self.assertEqual(state_path.read_bytes(), persisted)
        summary = state["summary"]
        row = state["series"][-1]
        self.assertEqual(len(state["series"]), 1)
        self.assertEqual(set(row["positions"]), {"513630"})
        self.assertEqual(row["positions"]["513630"]["quantity"], 80)
        self.assertEqual((row["cash"], row["market_value"], row["strategy_equity_gross"]), (199884, 128, 200012))
        self.assertEqual(summary["gross_realized_pnl"], 4)
        self.assertEqual(summary["current_strategy_return_pct_gross"], 0.006)
        self.assertEqual((summary["known_fees"], summary["trade_fact_count"]), (5, 2))
        self.assertEqual(summary["max_drawdown_pct"], 0)

    def test_missing_fill_rejects_partial_valuation(self):
        self.fills()
        self.write("data/state/account_fact.json", {"positions": [dict(self.position, quantity=81)]})
        with self.assertRaisesRegex(ValueError, "does not reconcile.*513630"):
            refresh_current_account_valuation_only(self.root)

    def test_only_active_etf_evidence_can_classify_broker_alias(self):
        self.fills()
        self.fill("wrong-type", "2026-12-21", "513630", "BUY", 10, 2, asset_type="STOCK")
        self.fill("shadow", "2026-12-22", "159248", "BUY", 2, 1, name="人工智能ETF",
                  replay_semantics="FACT_ENRICHMENT_ONLY")
        self.fill("retired", "2026-12-22", "159248", "BUY", 2, 1, name="人工智能ETF",
                  execution_status="SUPERSEDED")
        self.fill("unknown", "2026-12-23", "159248", "SELL", 5, 2, name="AI万家")
        self.assertEqual(
            {row["event_id"] for row in canonical_etf_trade_facts(self.root, [])},
            {"buy", "sell-alias", "future"},
        )


if __name__ == "__main__":
    unittest.main()
