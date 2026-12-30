from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from fixed_ratio_position_metrics import risk_quote_evidence, refresh_fixed_ratio_metrics, STATE_PATH
from market_data_guard import validate_market_row
from build_stock_context import build_managed_position_projection
from build_state_context import build_holding_risk_reviews
from sync_formal_files import overlay_latest_market_prices, fixed_ratio_metrics
import refresh_fixed_ratio_from_market_snapshot as refresh


class FixedRatioQuoteAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.account = {"updated_at":"2026-12-30T09:40:25+08:00", "positions":[
            {"code":"511270","quantity":100,"cost":120.111,"last_price":120.111}
        ]}
        self.write("data/state/account_fact.json", self.account)
        self.write("config/market/etf_monitor_universe.json", {"objects":[{"code":"511270"}]})

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, path, data):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data), encoding="utf-8")

    def sample(self, stamp):
        rel = f"data/market/snapshots/2026-12-30_{stamp}.json"
        d = json.loads((ROOT / rel).read_text())
        row = next(r for r in d["rows"] if r["symbol"] == "511270")
        self.write(rel, d)
        self.write("data/state/CURRENT.json", {"market_date": d["market_date"], "latest_snapshot":rel})
        return row, d

    def run_entry(self):
        with patch.object(refresh, "__file__", str(self.root / "scripts/refresh_fixed_ratio_from_market_snapshot.py")), patch.object(sys, "argv", ["refresh_fixed_ratio_from_market_snapshot.py"]):
            refresh.main()
        return json.loads((self.root / STATE_PATH).read_text())["positions"]["511270"]

    def test_real_lunch_observation_cannot_advance_peak_in_any_consumer(self):
        row, snap = self.sample("112019")
        self.assertTrue(risk_quote_evidence(row, snap)["eligible"])
        before = self.run_entry()
        self.assertAlmostEqual(before["high_water_return_pct"], (120.174/120.111-1)*100)
        row, snap = self.sample("113204")
        self.assertEqual(row["close"],120.184)
        self.assertEqual(row["freshness_status"],"FRESH") # frozen, erroneous label
        self.assertEqual(risk_quote_evidence(row,snap)["reason"],"MIDDAY_EFFECTIVE_TIME_UNVERIFIED")
        after = self.run_entry()
        self.assertEqual(after["high_water_return_pct"],before["high_water_return_pct"])
        self.assertEqual(after["coverage_as_of"],before["coverage_as_of"])
        projected = overlay_latest_market_prices(self.root,self.account["positions"])
        self.assertEqual(projected[0]["current_price"],120.184)
        self.assertEqual(fixed_ratio_metrics(projected[0],after)[2],"无法确认")
        rows = build_managed_position_projection(self.root,self.account)
        review = build_holding_risk_reviews(self.root,rows)[0]
        self.assertEqual(review["current_price"],120.184)
        self.assertIsNone(review["current_return_pct"])
        self.assertIsNone(review["take_profit_triggered"])
        self.assertIsNone(review["fixed_ratio_triggered"])
        self.assertEqual(review["forced_management_action"],"无法确认")
        self.assertEqual(self.run_entry()["high_water_return_pct"],before["high_water_return_pct"])
        self.sample("123529")
        self.assertEqual(self.run_entry()["high_water_return_pct"],before["high_water_return_pct"])
        self.sample("134403")
        updated = self.run_entry()
        self.assertAlmostEqual(updated["high_water_return_pct"],(120.197/120.111-1)*100)
        self.assertEqual(updated["coverage_as_of"],"2026-12-30T13:43:58+08:00")

    def test_verified_morning_reference_admitted_by_producer_only(self):
        row,snap = self.sample("113204")
        observed = datetime.fromisoformat(row["captured_at_beijing"])
        # Actual archived observation in lunch gets UNKNOWN, not FRESH.
        ok,reason = validate_market_row(row,"511270",market_date=snap["market_date"],now=observed.astimezone(timezone.utc))
        self.assertTrue(ok,reason)
        self.assertEqual(row["freshness_status"],"UNKNOWN")
        self.assertEqual(row["effective_market_time_beijing"],"")
        self.assertFalse(risk_quote_evidence(row,snap)["eligible"])
        row["provider_timestamp_ms"] = int(datetime.fromisoformat("2026-12-30T11:30:00+08:00").timestamp()*1000)
        ok,reason=validate_market_row(row,"511270",market_date=snap["market_date"],now=observed.astimezone(timezone.utc))
        self.assertTrue(ok,reason)
        self.assertEqual(row["freshness_status"],"SESSION_REFERENCE")
        self.assertEqual(risk_quote_evidence(row,snap)["effective_as_of"],"2026-12-30T11:30:00+08:00")
        row["provider_timestamp_ms"] += 1000
        self.assertTrue(validate_market_row(row,"511270",market_date=snap["market_date"],now=observed.astimezone(timezone.utc))[0])
        self.assertEqual(row["freshness_status"],"UNKNOWN")
        self.assertFalse(risk_quote_evidence(row,snap)["eligible"])

    def test_halt_future_auction_and_actual_close(self):
        row,snap = self.sample("134403")
        for mutation in ({"trading_status":"SUSPENDED","tradable":False},
                         {"market_phase":"OPENING_CALL_AUCTION"},
                         {"as_of_beijing":"2026-12-30T13:45:00+08:00"},
                         {"quality_status":"DEGRADED"}):
            self.assertFalse(risk_quote_evidence({**row,**mutation},snap)["eligible"],mutation)
        d=json.loads((ROOT/"data/market/snapshots/2026-12-29_150718.json").read_text())
        close_row=next(r for r in d["rows"] if r["symbol"]=="159307")
        quote=risk_quote_evidence(close_row,d)
        self.assertTrue(quote["eligible"])
        self.assertEqual(quote["effective_as_of"],"2026-12-29T15:00:00+08:00")
        self.assertFalse(risk_quote_evidence(close_row,{**d,"effective_market_time_beijing":""})["eligible"])

    def test_account_fallback_and_old_buy_id_never_reset_existing_lifecycle(self):
        row,snap=self.sample("112019")
        before=self.run_entry()
        account={**self.account,"positions":[{**self.account["positions"][0],"last_price":130}],
            "trades":[{"code":"511270","event_id":"old-unseen","side":"BUY","executed_at_beijing":"2026-12-30T09:38:21+08:00"}]}
        after=refresh_fixed_ratio_metrics(self.root,account)["511270"]
        self.assertEqual(after["lifecycle_id"],before["lifecycle_id"])
        self.assertEqual(after["high_water_return_pct"],before["high_water_return_pct"])
        self.assertEqual(after["coverage_as_of"],before["coverage_as_of"])
        after=refresh_fixed_ratio_metrics(self.root,{**account,"positions":[{**account["positions"][0],"quantity":200}]})["511270"]
        self.assertNotEqual(after["lifecycle_id"],before["lifecycle_id"])
        self.assertEqual(after["high_water_return_pct"],0)
        self.assertEqual(after["coverage_as_of"],"")

    def test_malformed_existing_peak_fails_without_reset(self):
        self.sample("112019")
        self.run_entry()
        path=self.root/STATE_PATH
        path.write_text("<<<<<<< Updated upstream\n",encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            self.run_entry()
        self.assertEqual(path.read_text(),"<<<<<<< Updated upstream\n")

    def test_real_git_stash_conflict_does_not_replace_latest_peak(self):
        # Reproduce a concurrent market/account update on the one JSON path.
        self.sample("112019")
        original=self.run_entry()
        self.write(STATE_PATH,{"positions":{"511270":original}})
        def git(*args, check=True):
            return subprocess.run(["git",*args], cwd=self.root,check=check,capture_output=True,text=True)
        git("init")
        git("config","user.name","test")
        git("config","user.email","test@example.com")
        git("add",STATE_PATH)
        git("commit","-m","base lifecycle")
        self.write(STATE_PATH,{"positions":{"511270":{**original,"high_water_return_pct":0.01}}})
        git("stash","push","-m","stale derived candidate")
        latest={**original,"high_water_return_pct":6.0,
                "high_water_at":"2026-12-30T13:43:58+08:00",
                "coverage_as_of":"2026-12-30T13:43:58+08:00",
                "peak_price":120.111*1.06}
        self.write(STATE_PATH,{"positions":{"511270":latest}})
        git("add",STATE_PATH)
        git("commit","-m","latest main market peak")
        self.assertNotEqual(git("stash","pop",check=False).returncode,0)
        with self.assertRaises(json.JSONDecodeError):
            refresh_fixed_ratio_metrics(self.root,self.account)
        git("restore","--source=HEAD","--staged","--worktree","--",STATE_PATH)
        new=refresh_fixed_ratio_metrics(self.root,self.account)["511270"]
        self.assertEqual(new["lifecycle_id"],latest["lifecycle_id"])
        self.assertEqual(new["high_water_return_pct"],6.0)
        self.assertEqual(new["coverage_as_of"],latest["coverage_as_of"])

    def test_verified_positive_old_peak_is_revalued_not_reset_on_cost_correction(self):
        self.write(STATE_PATH,{"positions":{"511270":{"lifecycle_id":"old","lifecycle_status":"ACTIVE",
            "baseline_cost":1.077,"baseline_at":"2026-12-17T11:58:00+08:00",
            "high_water_at":"2026-12-30T09:48:54+08:00","high_water_return_pct":(1.084/1.077-1)*100,
            "last_quantity":100,"seen_trade_event_ids":[]}}})
        p={**self.account["positions"][0],"cost":1.074,"last_price":1.076}
        record=refresh_fixed_ratio_metrics(self.root,{**self.account,"positions":[p]})["511270"]
        self.assertEqual(record["lifecycle_id"],"old")
        self.assertEqual(record["baseline_cost"],1.074)
        self.assertAlmostEqual(record["peak_price"],1.084)
        self.assertAlmostEqual(record["high_water_return_pct"],(1.084/1.074-1)*100)


if __name__=="__main__":
    unittest.main()
