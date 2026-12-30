from datetime import datetime
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import formal_etf_opportunity_discovery as d


class DiscoveryQuoteTimeAdmissionTests(unittest.TestCase):
    ROW = {"code":"511160","price":102.68,"change_pct":-.0029216131199882867,
           "amount":20780000.0,"high":102.689,"low":102.666,"open":102.677,"prev_close":102.683}
    DAY = "2026-12-30"

    @staticmethod
    def fixture():
        return json.loads((ROOT / "tests/replay/discovery_20261230_quote_time_fixture.json").read_text())

    def snap(self, stamp):
        return self.fixture()["snapshots"][f"{self.DAY}_{stamp}"]

    def test_real_four_noon_observations_are_reference_only(self):
        # 511160 frozen Discovery rows published at the actual four nodes.
        # Isolate the time gate using its actual retained 65-session evidence:
        # the same price would satisfy independent pullback checks at a verified
        # market time (economic eligibility is separately evaluated).
        history, dates = self.fixture()["history"], self.fixture()["dates"]
        self.assertIsNotNone(d._continuation_pullback_evidence(
            {**self.ROW, "provider_timestamp": "2026-12-30T11:30:00+08:00"}, history, self.DAY, dates))
        for stamp, observed in (("113204",1798601524000),("123529",1798603534000),
                                ("125253",1798603534000),("125713",1798606624000)):
            snap=self.snap(stamp)
            row={**self.ROW,"provider_timestamp":observed}
            proof=d._discovery_quote_time_evidence(row,self.DAY,snap,datetime.fromisoformat(snap["captured_at_beijing"])+d.timedelta(seconds=60))
            self.assertEqual(proof["status"],"REFERENCE_ONLY",stamp)
            self.assertEqual(proof["effective_market_time_beijing"],"")
            self.assertIsNone(d._continuation_pullback_evidence(row,history,self.DAY,dates))

    def test_valid_morning_reference_and_continuous_price_remain_eligible(self):
        snap=self.snap("113204")
        row={**self.ROW,"provider_timestamp":"2026-12-30T11:30:00+08:00"}
        proof=d._discovery_quote_time_evidence(row,self.DAY,snap,datetime.fromisoformat(snap["captured_at_beijing"]))
        self.assertEqual(proof["status"],"DIRECTIONAL_ELIGIBLE")
        self.assertEqual(proof["effective_market_time_beijing"],row["provider_timestamp"])
        snap=self.snap("130638")
        row={**self.ROW,"provider_timestamp":1798607197000}
        self.assertEqual(d._discovery_quote_time_evidence(row,self.DAY,snap,datetime.fromisoformat(snap["captured_at_beijing"])+d.timedelta(seconds=60))["status"],"DIRECTIONAL_ELIGIBLE")

    def test_unverified_new_opportunity_is_excluded_but_held_evidence_remains(self):
        valid={**self.ROW,"code":"159930","name":"能源ETF","market_id":0,
               "provider_timestamp":"2026-12-30T11:30:00+08:00","return_60d_pct":5.0}
        invalid={**valid,"code":"159931","provider_timestamp":"2026-12-30T11:31:30+08:00"}
        held={**invalid,"code":"159932"}
        dates=d._pullback_history_dates(ROOT,self.DAY,"2026-12-29")
        bars=[{"date":date,"close":1+i/1000,"low":.99+i/1000,
               "amount":20000000,"volume":20000000,"_provider":"tencent_qq_history"}
              for i,date in enumerate(dates)]
        result=d.discover_formal_candidates(ROOT,market_date=self.DAY,required_history_end_date="2026-12-29",
             managed_codes={"159932"},held_codes={"159932"},spot_rows=[valid,invalid,held],
             history_by_code={r["code"]:bars for r in (valid,invalid,held)},quote_snapshot=self.snap("113204"))
        self.assertEqual(result["directional_quote_eligible_count"],1)
        self.assertEqual(result["directional_quote_reference_only_count"],2)
        self.assertNotEqual(result["coverage_status"],"COMPLETE")
        self.assertNotIn("159931",[r["code"] for r in result["candidates"]])
        review=next(r for r in result["holding_reviews"] if r["code"]=="159932")
        self.assertEqual(review["discovery_spot"]["quote_time_evidence"]["status"],"REFERENCE_ONLY")
        self.assertIsNone(review.get("default_recommendation"))

    def test_same_node_broad_quote_before_discovery_observation_can_postdate_base_snapshot(self):
        snap = self.snap("141013")
        # Actual Discovery record for 159281 at 14:10:18, prior to the
        # node's 14:10:26 formation; snapshot itself was 14:10:13.
        row = {**self.ROW, "code": "159281", "provider_timestamp": "2026-12-30T14:10:18+08:00"}
        formed = datetime.fromisoformat("2026-12-30T14:10:26+08:00")
        self.assertEqual(d._discovery_quote_time_evidence(row, self.DAY, snap, formed)["status"], "DIRECTIONAL_ELIGIBLE")
        self.assertEqual(d._discovery_quote_time_evidence(row, self.DAY, snap, datetime.fromisoformat(snap["captured_at_beijing"]))["status"], "REFERENCE_ONLY")

    def test_verified_overlay_owns_provenance_even_when_price_is_identical(self):
        snap=self.snap("113204")
        verified=next(row for row in snap["rows"] if row.get("symbol")=="511270")
        row={**self.ROW,"provider_timestamp":"2026-12-30T11:30:00+08:00","_verified_spot_row":verified}
        self.assertEqual(d._discovery_quote_time_evidence(row,self.DAY,snap,datetime.fromisoformat(snap["captured_at_beijing"]))["status"],"REFERENCE_ONLY")

    def test_verified_close_not_confused_with_postclose_observation(self):
        snap=self.fixture()["snapshots"]["2026-12-29_150718"]
        verified=next(row for row in snap["rows"] if row.get("symbol")=="159307")
        row={**self.ROW,"provider_timestamp":verified["provider_timestamp_ms"],"_verified_spot_row":verified}
        proof=d._discovery_quote_time_evidence(row,"2026-12-29",snap,datetime.fromisoformat(snap["captured_at_beijing"]))
        self.assertEqual(proof["effective_market_time_beijing"],"2026-12-29T15:00:00+08:00")
        self.assertEqual(proof["status"],"DIRECTIONAL_ELIGIBLE")
        self.assertEqual(d._discovery_quote_time_evidence({**row,"_verified_spot_row":None},"2026-12-29",snap,datetime.fromisoformat(snap["captured_at_beijing"]))["status"],"REFERENCE_ONLY")


if __name__=="__main__":
    unittest.main()
