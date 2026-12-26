import json
from pathlib import Path
import tempfile
import unittest

from scripts.build_weekly_return_attribution import project


class WeeklyReviewExactBoundary(unittest.TestCase):
    def test_holiday_boundary_exact_broker_accounts_and_unknown_amounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def save(name, value):
                p = root / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(value), encoding="utf-8")

            def account(day, quantity, total, name, observed="16:01", **kwargs):
                save("requests/account_sync/" + name + ".json", {
                    "market_date": day, "request_type": "ACCOUNT_FACT_REFRESH",
                    "formal_fact_type": "BROKER_SCREENSHOT_ACCOUNT_FACT",
                    "source": "CHATGPT_USER_BROKER_SCREENSHOT",
                    "screenshot_captured_at_beijing": f"{day}T{observed}:00+08:00",
                    "account_fact": {"last_confirmed_market_date": day, "status": "VALID",
                                     "total_asset": total, "positions": [{"code": "159307", "quantity": quantity}],
                                     **kwargs},
                })

            def trade(name, **fields):
                trade = {"event_id": name, "code": "159307", "side": "SELL",
                         "execution_status": "EXECUTED", "quantity": 2, "price": 2}
                save(f"events/trades/{name}.json", {**trade, **fields})

            save("config/market/a_share_trading_calendar_2026.json", {
                "coverage_start": "2026-12-01", "coverage_end": "2027-01-31",
                "closed_dates": ["2027-01-01"],
            })
            account("2026-12-24", 87, 1000, "wrong-date")
            account("2026-12-25", 10, 1000, "opening")
            account("2026-12-25", 1, 1000, "intraday", observed="14:59")
            account("2026-12-31", 8, 1002, "ending")
            account("2026-12-31", 1, 800, "partial", observed="17:00", positions_completeness="PARTIAL")
            trade("valid", executed_at_beijing="2026-12-31T11:00:00+08:00",
                  confirmed_at_beijing="2027-01-04T15:00:00+08:00", fee_amount=0,
                  fee_status="PENDING")
            trade("confirmation-only", confirmed_at_beijing="2026-12-31T15:00:00+08:00")
            trade("superseded", execution_date="2026-12-31", execution_status="SUPERSEDED")
            trade("fee-overlay", execution_date="2026-12-31", replay_semantics="FACT_ENRICHMENT_ONLY")

            cur = {"market_date": "2026-12-31"}
            proof = {**cur, "verified_session_close": True}
            result = project(root, cur, proof)
            self.assertEqual(result["opening_close_market_date"], "2026-12-25")
            self.assertEqual(result["observed_total_asset_change"], 2)
            self.assertEqual(result["confirmed_trade_count"], 1)
            self.assertEqual(result["position_quantity_bridge"]["status"], "MATCHED")
            self.assertIsNone(result["confirmed_trade_fees"])
            self.assertIsNone(result["confirmed_trade_cash_flow"])
            self.assertEqual(result["unknown_fee_count"], 1)
            self.assertIsNone(result["strict_decomposition"]["realized_pnl"])
            self.assertEqual(project(root, cur, {**proof, "verified_session_close": False})["status"], "NOT_AVAILABLE")
            (root / "requests/account_sync/opening.json").unlink()
            missing = project(root, cur, proof)
            self.assertIsNone(missing["observed_total_asset_change"])
            self.assertEqual(missing["opening_account_source"], "")
            self.assertEqual(missing["position_quantity_bridge"]["status"], "UNCONFIRMED")
