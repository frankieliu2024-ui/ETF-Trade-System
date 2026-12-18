import json
import tempfile
import unittest
from pathlib import Path

from scripts.ensure_account_fact_current import ensure_account_fact_current


class AccountFactRolloverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "config/market").mkdir(parents=True)
        (self.root / "data/state").mkdir(parents=True)
        (self.root / "config/market/a_share_trading_calendar_2026.json").write_text(
            json.dumps({"closed_dates": []}), encoding="utf-8"
        )

    def tearDown(self):
        self.temp.cleanup()

    def write_account(self, payload):
        (self.root / "data/state/account_fact.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )

    def read_account(self):
        return json.loads((self.root / "data/state/account_fact.json").read_text())

    def test_unlocks_prior_day_buys_on_next_trading_day(self):
        self.write_account(
            {
                "last_confirmed_market_date": "2026-12-17",
                "positions": [
                    {"code": "159307", "asset_type": "ETF", "quantity": 14600, "available_quantity": 4600},
                    {"code": "515880", "asset_type": "ETF", "quantity": 11700, "available_quantity": 0},
                ],
            }
        )
        result = ensure_account_fact_current(self.root, "2026-12-18")
        account = self.read_account()
        self.assertEqual(result["status"], "UPDATED")
        self.assertEqual([p["available_quantity"] for p in account["positions"]], [14600, 11700])
        self.assertEqual(account["availability_rollover_market_date"], "2026-12-18")

    def test_is_idempotent(self):
        self.write_account(
            {
                "last_confirmed_market_date": "2026-12-17",
                "positions": [{"code": "515880", "asset_type": "ETF", "quantity": 11700, "available_quantity": 0}],
            }
        )
        first = ensure_account_fact_current(self.root, "2026-12-18")
        first_payload = self.read_account()
        second = ensure_account_fact_current(self.root, "2026-12-18")
        second_payload = self.read_account()
        self.assertEqual(first["status"], "UPDATED")
        self.assertEqual(second["reason"], "already_rolled_for_market_date")
        self.assertEqual(first_payload, second_payload)
