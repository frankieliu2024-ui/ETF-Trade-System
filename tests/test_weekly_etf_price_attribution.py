import unittest

from scripts.build_weekly_return_attribution import _weekly_etf_price_bridge


def account(qty, market_value):
    return {"positions": [{"code": "159307", "asset_type": "ETF", "quantity": qty, "market_value": market_value}]}


def fill(side, qty, price, day, timestamp=None, fee=None):
    return {"code": "159307", "asset_type": "ETF", "side": side, "quantity": qty, "price": price,
            "execution_date": day, "executed_at_beijing": timestamp,
            "reported_amount": qty * price, "fee_amount": fee}


class WeeklyEtfPriceAttributionTests(unittest.TestCase):
    def test_gross_realized_and_open_split_use_opening_mark_not_lifetime_cost(self):
        start = account(10, 100)
        start["positions"][0]["cost"] = 1  # Irrelevant lifetime account cost.
        trades = [fill("SELL", 4, 12, "2026-12-22"), fill("BUY", 2, 11, "2026-12-23")]
        got = _weekly_etf_price_bridge(start, account(8, 104), trades, "MATCHED")
        self.assertEqual(got["gross_price_pnl"], 30)
        self.assertEqual(got["realized_vs_opening_mark"], 8)
        self.assertEqual(got["unrealized_vs_period_basis"], 22)
        self.assertEqual(got["unknown_etf_fee_count"], 2)
        self.assertIsNone(got["gross_price_pnl_after_confirmed_trade_fees"])
        self.assertIsNone(got["net_etf_pnl"])
        self.assertIsNone(got["nontrade_cash_flow"])
        for index, fee in enumerate((0.25, 0.75)):
            trades[index]["fee_amount"] = fee
        known = _weekly_etf_price_bridge(start, account(8, 104), trades, "MATCHED")
        self.assertEqual(known["gross_price_pnl_after_confirmed_trade_fees"], 29)
        self.assertIsNone(known["net_etf_pnl"])

    def test_order_ambiguity_only_disables_the_realized_split(self):
        trades = [fill("SELL", 4, 12, "2026-12-22"), fill("BUY", 2, 11, "2026-12-22")]
        got = _weekly_etf_price_bridge(account(10, 100), account(8, 104), trades, "MATCHED")
        self.assertEqual(got["gross_price_pnl"], 30)
        self.assertIsNone(got["realized_vs_opening_mark"])
        self.assertIsNone(got["unrealized_vs_period_basis"])
        trades[0]["executed_at_beijing"] = "2026-12-22T10:01:00+08:00"
        trades[1]["executed_at_beijing"] = "2026-12-22T09:31:00+08:00"
        exact = _weekly_etf_price_bridge(account(10, 100), account(8, 104), trades, "MATCHED")
        self.assertEqual(exact["realized_vs_opening_mark"], 8)

    def test_incomplete_or_conflicting_facts_never_become_numbers(self):
        start = account(10, 100)
        end = account(8, 104)
        trades = [fill("SELL", 4, 12, "2026-12-22"), fill("BUY", 2, 11, "2026-12-23")]
        for a, b, ts, quality in (
            (start, end, trades, "UNCONFIRMED"),
            (account(10, None), end, trades, "MATCHED"),
            (start, account(9, 104), trades, "MATCHED"),
            (start, end, [{**trades[0], "reported_amount": 100}, trades[1]], "MATCHED"),
            (start, end, [{**trades[0], "asset_type": "STOCK"}, trades[1]], "MATCHED"),
        ):
            with self.subTest(a=a, b=b, ts=ts, quality=quality):
                self.assertIsNone(_weekly_etf_price_bridge(a, b, ts, quality)["gross_price_pnl"])


if __name__ == "__main__":
    unittest.main()
