import copy
import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from scripts import formal_etf_opportunity_discovery as d
from scripts import state_manager
from scripts.pulse_history import merge_discovery_history_cache

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "tests/replay/discovery_20261230_t5_t10_fixture.json").read_text())
TECH = ("562570", "560850", "562920", "159613")


def replay_row(code):
    sample = FIXTURE["samples"][code]
    bar, previous = sample["anchor_bar"], sample["history"][-1]
    # Session-close bar replay, not a claim of original provider timestamp.
    return {"code": code, "name": sample["name"], "price": bar["close"],
            "market_id": 1 if code.startswith("5") else 0, "prev_close": previous["close"],
            "amount": bar["amount"], "volume": bar["volume"], "low": bar["low"],
            "high": bar["high"], "open": bar["open"], "change_pct": (bar["close"]/previous["close"]-1)*100,
            "return_60d_pct": None, "provider_timestamp": sample["anchor"]+"T15:00:00+08:00",
            "_discovery_quote_time": {"status": "DIRECTIONAL_ELIGIBLE", "effective_market_time_beijing": sample["anchor"]+"T15:00:00+08:00"}}


class DiscoveryResearchTests(TestCase):
    def test_actual_four_t5_samples_are_independent_early_not_buy(self):
        day = "2026-12-23"
        rows = [replay_row(c) for c in TECH]
        histories = {c: FIXTURE["samples"][c]["history"] for c in TECH}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            cal = root / "config/market/a_share_trading_calendar_2026.json"
            cal.parent.mkdir(parents=True)
            cal.write_bytes((ROOT / "config/market/a_share_trading_calendar_2026.json").read_bytes())
            result = d.discover_formal_candidates(root, market_date=day,
                required_history_end_date="2026-12-22", managed_codes=set(), spot_rows=rows,
                history_by_code=histories, quote_snapshot={"market_date":day,"node":"close","captured_at_beijing":day+"T15:00:00+08:00"})
        self.assertEqual(result["history_attempted_count"], 3)  # 560850 actually traded only ~3.69m at T-5
        self.assertEqual(result["opportunity_history_success_budget"], 12)
        self.assertEqual({r["code"] for r in result["candidates"]}, set(TECH) - {"560850"})
        for item in result["candidates"]:
            self.assertEqual(item["opportunity_path"], "MEDIUM_REPAIR_PULLBACK")
            self.assertEqual(item["candidate_selection_tier"], "EARLY")
            self.assertEqual(item["research_path_evidence"]["status"], "INDEPENDENT_EARLY_EVIDENCE")
            self.assertIsNone(item.get("default_recommendation"))
            self.assertFalse(item["trial_confirm_permission"])
            self.assertFalse(item["decision_output_generated"])
            self.assertIsNone(item["discovery_spot"]["return_60d_pct"])
            self.assertLess(item["completed_session_features"]["returns_pct"]["60"], 0)
            self.assertGreater(item["completed_session_features"]["returns_pct"]["20"], 0)

    def test_prior_cache_lead_real_159613_is_not_current_history(self):
        raw = replay_row("159613")
        dates = d._pullback_history_dates(ROOT, "2026-12-23","2026-12-22")
        stale = FIXTURE["samples"]["159613"]["dated_history"]
        self.assertEqual(d._pit_feature_history(raw,(stale,),dates), raw)
        row = d._dated_repair_lead(raw,stale,dates)
        self.assertEqual(row["_dated_repair_lead"]["as_of"],"2026-12-18")
        self.assertNotIn("_pit_completed_features",row)
        self.assertIn("HISTORICAL_REPAIR_LEAD", d._information_classes(row,-1.0))
        self.assertIsNone(d._effective_completed_r60(row))
        self.assertIsNone(d._research_pullback_evidence(row,-1.0))

    def test_actual_positive_completed_60d_fallback_not_raw_quote(self):
        raw = replay_row("159307")
        history = FIXTURE["samples"]["159307"]["history"]
        dates = d._pullback_history_dates(ROOT,"2026-12-29","2026-12-28")
        row = d._pit_feature_history(raw,(history,),dates)
        self.assertIsNone(row["return_60d_pct"])
        self.assertEqual(d._effective_completed_r60(row),row["_pit_completed_features"]["returns_pct"]["60"])
        self.assertIsNotNone(d._effective_completed_r60(row))
        self.assertIsNotNone(row["_pit_completed_features"]["returns_pct"]["10"])
        bad = copy.deepcopy(history); bad[-1]["close"] *= 1.01
        self.assertNotIn("_pit_completed_features",d._pit_feature_history(raw,(bad,),dates))
        bad = copy.deepcopy(history); bad[-2]["_provider"] = "other"
        self.assertNotIn("_pit_completed_features",d._pit_feature_history(raw,(bad,),dates))

    def test_t10_stabilization_is_validation_lead_not_guaranteed_admission(self):
        raw = replay_row("159281")
        history = FIXTURE["samples"]["159281"]["history"]
        dates = d._pullback_history_dates(ROOT,"2026-12-16","2026-12-15")
        row = d._pit_feature_history(raw,(history,),dates)
        # Conditional relative feedback comparison, not the unretained actual broad median.
        proof = d._research_pullback_evidence(row, raw["change_pct"]-.1)
        self.assertEqual(proof["path"],"WEAK_REPAIR_STABILIZATION")
        self.assertEqual(proof["status"],"VALIDATION_LEAD_ONLY")
        self.assertIsNone(d._research_pullback_evidence(row, raw["change_pct"]+.1))
        self.assertIsNone(d._research_pullback_evidence({**row,"low":row["low"]*.8}, -10))

    def test_actual_close_core_row_replay_requires_direct_source_and_time(self):
        snap = FIXTURE["close_snapshot"]
        row = snap["rows"][0]
        receipt = "2026-12-30T15:07:43+08:00"  # simulated broad batch receipt within observed run
        broad = {"code":row["symbol"],"market_id":0,"price":row["close"],"provider_timestamp":row["provider_timestamp_ms"],
                 "provider_symbol":row["provider_symbol"],"broad_quote_source":"TENCENT_QQ",
                 "broad_provider_observed_at_beijing":receipt,"tradable":True,"trading_status":"TRADING",
                 **{k:row[k] for k in ("open","high","low","volume","amount","prev_close")}}
        observed = datetime.fromisoformat(receipt)
        proof = d._discovery_quote_time_evidence(broad,"2026-12-30",snap,observed)
        self.assertEqual(proof["reason"],"DIRECT_TENCENT_SESSION_CLOSE_REFERENCE")
        self.assertEqual(proof["effective_market_time_beijing"],"2026-12-30T15:00:00+08:00")
        self.assertNotEqual(proof["provider_observed_quote_time_beijing"],proof["effective_market_time_beijing"])
        self.assertEqual(d._discovery_quote_time_evidence({**broad,"provider_symbol":"sz999999"},"2026-12-30",snap,observed)["status"],"REFERENCE_ONLY")
        self.assertEqual(d._discovery_quote_time_evidence({**broad,"broad_provider_observed_at_beijing":"2026-12-30T16:00:00+08:00"},"2026-12-30",snap,observed+timedelta(hours=1))["status"],"REFERENCE_ONLY")
        reference = d._broad_close_reference([{**broad,"_discovery_quote_time":proof}], snap, "2026-12-30")
        self.assertEqual(len(reference["bars"]),1)
        self.assertEqual(reference["bars"]["159307"]["close"],row["close"])

    def test_identity_failure_rehydrates_only_old_identities_and_stays_partial(self):
        day = "2026-12-30"
        identities = [{"code":str(510000+i),"market_id":1,"name":f"ETF{i}"} for i in range(100)]
        catalog = d._identity_catalog(identities,day)
        quotes = [{"code":"510000","price":1.0}]
        with patch.object(d,"fetch_hithink_etf_master",side_effect=TimeoutError("actual fixture handshake")),patch.object(
            d,"_hydrate_tencent_identities",return_value=(quotes,{"requested_identity_count":100,"tencent_quote_count":1,"tencent_failed_batch_count":0})) as hydrate:
            rows,meta=d.fetch_reconciled_broad_etf_spot(day,catalog)
        self.assertEqual(rows,quotes)
        self.assertTrue(meta["fallback_used"])
        self.assertEqual(meta["identity_catalog_status"],"PREVIOUS_IDENTITY_ONLY")
        self.assertEqual(hydrate.call_args.args[0],catalog["identities"])
        self.assertNotIn("price",catalog["identities"][0])

    def test_cold_start_uses_supplemental_identity_never_its_price(self):
        old_quote = {"code":"510001","name":"ETF","market_id":1,"price":99.0}
        current_quote = {"code":"510001","price":1.0}
        with patch.object(d,"fetch_hithink_etf_master",side_effect=TimeoutError("primary unavailable")), patch.object(
            d,"fetch_broad_etf_spot",return_value=[old_quote]), patch.object(d,"_hydrate_tencent_identities",
            return_value=([current_quote],{"requested_identity_count":1,"tencent_quote_count":1,"tencent_failed_batch_count":0})) as hydrate:
            rows,meta=d.fetch_reconciled_broad_etf_spot("2026-12-30")
        self.assertEqual(rows,[current_quote])
        self.assertNotIn("price", hydrate.call_args.args[0][0])
        self.assertEqual(meta["identity_catalog_status"],"SUPPLEMENTAL_IDENTITY_ONLY")
        self.assertIsNone(meta["identity_catalog"])

    def test_late_close_reference_requires_exact_retained_fields(self):
        snap=copy.deepcopy(FIXTURE["close_snapshot"])
        source=snap["rows"][0]
        row={"code":source["symbol"],"market_id":0,"provider_symbol":source["provider_symbol"],"broad_quote_source":"TENCENT_QQ",
             "provider_timestamp":source["provider_timestamp_ms"],"tradable":True,"price":source["close"],
             **{k:source[k] for k in ("open","high","low","volume","amount","prev_close")}}
        snap["market_phase"]="OUTSIDE_SESSION"
        snap["captured_at_beijing"]="2026-12-30T17:00:00+08:00"
        stamp=datetime.fromisoformat(snap["captured_at_beijing"])
        self.assertEqual(d._discovery_quote_time_evidence(row,"2026-12-30",snap,stamp)["status"],"REFERENCE_ONLY")
        ref={**{k:row[k] for k in ("open","high","low","volume","amount","prev_close")},
             "close":row["price"],"date":"2026-12-30","_provider":"tencent_qq_verified_close_reference",
             "effective_market_time_beijing":"2026-12-30T15:00:00+08:00"}
        row["_retained_same_day_close_reference"]=ref
        self.assertEqual(d._discovery_quote_time_evidence(row,"2026-12-30",snap,stamp)["reason"],"RETAINED_VERIFIED_COMPLETED_CLOSE_REFERENCE")
        self.assertEqual(d._discovery_quote_time_evidence({**row,"price":row["price"]+.001},"2026-12-30",snap,stamp)["status"],"REFERENCE_ONLY")

    def test_unavailable_and_partial_are_not_full_analysis_ready(self):
        for status,coverage,ready in (("DEGRADED","UNAVAILABLE",False),("DEGRADED","PARTIAL",False),("READY","COMPLETE",True)):
            dsc={"status":status,"coverage_status":coverage,"generated_at_beijing":"t","latest_snapshot":"s","candidates":[]}
            ranking=state_manager._extend_capital_comparison_with_discovery({},dsc)
            result=state_manager._discovery_batch_readiness(dsc,ranking)
            self.assertEqual(result["status"],"ALIGNED")
            self.assertEqual(result["analysis_ready"],ready)
            self.assertEqual(ranking["formal_discovery_ingress_status"],"COMPLETE_NO_CANDIDATES" if ready else "DISCOVERY_UNAVAILABLE")

    def test_lightweight_close_cache_is_not_full_history_and_rebase_keeps_it(self):
        with TemporaryDirectory() as directory:
            root=Path(directory)
            day="2026-12-30"
            packet={"market_date":day,"source":"TENCENT_QQ","source_snapshot_digest":"test","bars":{"159307":{"date":day,"close":1,"_provider":"tencent_qq_verified_close_reference","effective_market_time_beijing":day+"T15:00:00+08:00"}}}
            d.persist_discovery_history_snapshot(root,day,{},packet)
            d.persist_discovery_history_snapshot(root,day,{})
            self.assertEqual(d.load_discovery_history_snapshot(root,day),{})
            bars,_=d._load_broad_close_history(root,[day])
            self.assertEqual(bars["159307"][0]["close"],1)
            path=d._history_snapshot_path(root,day);incoming=root/"incoming.json"
            incoming.write_text(json.dumps({"market_date":day,"histories":{"x":[{"date":day}]}}))
            merge_discovery_history_cache(path,incoming)
            self.assertEqual(json.loads(path.read_text())["broad_close_reference"],packet)

    def test_real_provider_adapter_volume_reaches_broad_close_gate_and_late_corroboration(self):
        snap=copy.deepcopy(FIXTURE["close_snapshot"])
        core=snap["rows"][0]
        quote={"name":core["provider_name"],"last_price":core["close"],"prev_price":core["prev_close"],
               "price_change_ratio_pct":core["change_pct"],"turnover":core["amount"],"volume":core["volume"],
               "open_price":core["open"],"high_price":core["high"],"low_price":core["low"],
               "provider_timestamp_ms":core["provider_timestamp_ms"],"provider_symbol":core["provider_symbol"],
               "trading_status":core["trading_status"],"tradable":core["tradable"]}
        identity={"code":core["symbol"],"name":core["provider_name"],"market_id":0}
        row=d._tencent_spot_row(identity,quote)
        self.assertEqual(row["volume"],core["volume"])
        row["broad_provider_observed_at_beijing"]="2026-12-30T15:07:43+08:00"
        observed=datetime.fromisoformat(row["broad_provider_observed_at_beijing"])
        self.assertEqual(d._discovery_quote_time_evidence(row,"2026-12-30",snap,observed)["reason"],
                         "DIRECT_TENCENT_SESSION_CLOSE_REFERENCE")
        # Simulated late rerun of the same verified core close. The exact
        # raw adapter fields corroborate source semantics, not a new trade.
        snap["market_phase"]="OUTSIDE_SESSION"
        snap["captured_at_beijing"]="2026-12-30T16:30:00+08:00"
        row["broad_provider_observed_at_beijing"]="2026-12-30T16:30:05+08:00"
        observed=datetime.fromisoformat(row["broad_provider_observed_at_beijing"])
        corroboration=d._corroborate_broad_close_source([row],[core],snap)
        self.assertTrue(corroboration["confirmed"])
        self.assertEqual(corroboration["matched"],1)
        row["_broad_close_source_corroboration"]=corroboration
        proof=d._discovery_quote_time_evidence(row,"2026-12-30",snap,observed)
        self.assertEqual(proof["reason"],"DIRECT_TENCENT_CORROBORATED_LATE_CLOSE_REFERENCE")
        self.assertEqual(proof["effective_market_time_beijing"],"2026-12-30T15:00:00+08:00")
        self.assertNotEqual(proof["provider_observed_quote_time_beijing"],proof["effective_market_time_beijing"])
        self.assertEqual(d._discovery_quote_time_evidence({**row,"volume":None},"2026-12-30",snap,observed)["status"],"REFERENCE_ONLY")
        self.assertFalse(d._corroborate_broad_close_source([{**row,"amount":row["amount"]+1}],[core],snap)["confirmed"])
        packet=d._broad_close_reference([{**row,"_discovery_quote_time":proof}],snap,"2026-12-30")
        self.assertEqual(packet["bars"][core["symbol"]]["volume"],core["volume"])

    def test_real_admitted_holding_never_enters_new_candidates(self):
        day="2026-12-23"
        rows=[replay_row(c) for c in TECH]
        histories={c:FIXTURE["samples"][c]["history"] for c in TECH}
        with TemporaryDirectory() as directory:
            root=Path(directory)
            cal=root/"config/market/a_share_trading_calendar_2026.json"
            cal.parent.mkdir(parents=True)
            cal.write_bytes((ROOT/"config/market/a_share_trading_calendar_2026.json").read_bytes())
            result=d.discover_formal_candidates(root,market_date=day,required_history_end_date="2026-12-22",
                managed_codes={"562570"},held_codes={"562570"},spot_rows=rows,history_by_code=histories,
                quote_snapshot={"market_date":day,"node":"close","captured_at_beijing":day+"T15:00:00+08:00"})
        self.assertEqual(result["holding_history_success_budget"],1)
        self.assertEqual(result["opportunity_history_success_budget"],12)
        self.assertEqual(result["opportunity_history_succeeded_count"],2)
        self.assertEqual({x["code"] for x in result["candidates"]},{"562920","159613"})
        holding=result["holding_reviews"][0]
        self.assertEqual(holding["code"],"562570")
        self.assertEqual(holding["evaluation_status"],"DISCOVERY_ADMITTED")
        self.assertIsNone(holding["candidate_selection_tier"])
        self.assertIsNone(holding["default_recommendation"])
        self.assertFalse(holding["trial_confirm_permission"])
        self.assertEqual(holding["sell_conclusion"],"NO_SELL_CONCLUSION")
        # Compatibility with actual older output shape: preserve source bytes
        # but exclude the held object when consuming candidate identity.
        legacy={"discovery":{"candidates":[holding,*result["candidates"]],"holding_reviews":[holding]}}
        self.assertEqual({x["code"] for x in state_manager.formal_discovery_candidates(legacy)},{"562920","159613"})
