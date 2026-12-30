from datetime import date,timedelta
from unittest import TestCase

from scripts import discovery_active_return as ar


DAY="2026-12-30"


def synthetic(code,prices,spot,*,name=None,exposure=None,price_only=False,economic=True,guard=None,compression=None):
    # Synthetic orderly previous sessions only. Producer-certified dates and
    # basis represent an isolated contract test, not actual market data.
    end=date.fromisoformat("2026-12-29")
    bars=[{"date":(end-timedelta(days=len(prices)-i-1)).isoformat(),"close":p,
           "open":p,"high":p*1.01,"low":p*.99,"volume":1e6,"amount":1e7,
           "_provider":"hithink_finance_history"} for i,p in enumerate(prices)]
    proof={"status":"CONFIRMED_PRICE_ONLY" if price_only else "CONFIRMED","provider":"hithink_finance_history",
           "sample_count":len(bars),"end_date":bars[-1]["date"],
           "prior_5d_low":min(i["low"] for i in bars[-5:]),"prior_5d_high":max(i["high"] for i in bars[-5:]),
           "prior_5d_range_vs_preceding_20d":compression,
           "volume_amount_trend":{"amount":{"status":"CONFIRMED","recent_5_avg":1e7,"baseline_20_avg":1.2e7,"trend":"STABLE"},
                                  "volume":{"status":"CONFIRMED","recent_5_avg":1e6,"baseline_20_avg":1.2e6,"trend":"STABLE"}}}
    row={"code":code,"name":name or code+"ETF","exposure_key":exposure or code,"price":spot,"open":spot*.99,
         "high":spot*1.01,"low":spot*.98,"prev_close":prices[-1],"amount":1.4e7,"volume":1.5e6,
         "broad_quote_source":"TENCENT_QQ","_research_economic_eligible":economic,
         "_discovery_quote_time":{"status":"DIRECTIONAL_ELIGIBLE","effective_market_time_beijing":DAY+"T10:00:00+08:00"},
         "_pit_completed_features":proof}
    if guard: row["_product_evidence_guard"]={"status":guard}
    proof.update(ar.add_research_price_features(row,bars))
    return row,bars


class DiscoveryActiveReturnTests(TestCase):
    def test_all_identity_scan_and_deep_adjustment_without_positive_response(self):
        rows=[synthetic("DEEP"+str(i),[100-j*(.03+.002*i) for j in range(65)],97-i*.2)[0]
              for i in range(30)]
        missing={"code":"M","name":"Missing","_discovery_quote_time":{"status":"REFERENCE_ONLY"}}
        carry=synthetic("CARRY",[100-j*.1 for j in range(65)],92,economic=False)[0]
        result=ar.build_active_return_discovery([*rows,missing,carry],market_date=DAY,max_highlights=24)
        self.assertEqual(result["coverage"]["passed_identity_count"],32)
        self.assertEqual(result["coverage"]["observable_research_count"],30)
        self.assertEqual(result["path_counts"]["DEEP_ADJUSTMENT_REVERSAL"],30)
        self.assertLessEqual(result["coverage"]["highlight_count"],24)
        self.assertEqual(len(result["objects"]),32)
        self.assertEqual(len({v["exposure_key"] for v in result["highlights"]}),len(result["highlights"]))
        self.assertTrue(any(v["not_highlighted_reason"]=="DISPLAY_CAP_ONLY" for v in result["objects"]))
        self.assertFalse(next(v for v in result["objects"] if v["code"]=="CARRY")["paths"])
        for row in rows:
            obj=next(o for o in result["objects"] if o["code"]==row["code"])
            path=next(p for p in obj["paths"] if p["path"]=="DEEP_ADJUSTMENT_REVERSAL")
            self.assertLess(path["evidence"]["completed_return_20d_pct"],0)
        deep=[v for v in result["highlights"] if v["primary_path"]=="DEEP_ADJUSTMENT_REVERSAL" and v["horizon"]=="T+5"]
        self.assertEqual([v["path_comparison_values"][0] for v in deep],sorted([v["path_comparison_values"][0] for v in deep],reverse=True))

    def test_price_only_bridge_short_history_and_unknown_volume(self):
        row,bars=synthetic("SHORT",[100+i*.1 for i in range(8)],102,price_only=True)
        r=ar.build_active_return_discovery([row],market_date=DAY)
        o=r["objects"][0]
        self.assertEqual(o["validation_status"],"VERIFIED_PRICE_ONLY_RESEARCH")
        self.assertIn("SHORT_HISTORY_STRUCTURE",{p["path"] for p in o["paths"]})
        self.assertNotIn("current_volume_vs_completed_20d_mean",o["features"])
        self.assertIsNone(o["features"]["completed_return_60d_pct"])
        self.assertEqual(o["features"]["historical_price_space"]["T+10"]["status"],"UNAVAILABLE_COMPLETE_OHLC")
        self.assertFalse(ar.add_research_price_features(row,bars[1:]))
        self.assertFalse(ar.add_research_price_features(row,[*bars[:-1],{**bars[-1],"date":"2026-12-30"}]))
        bars[-1].pop("high")
        fields=ar.add_research_price_features(row,bars)["research_features"]
        self.assertLess(fields["historical_price_space"]["T+5"]["sample_count"],fields["historical_price_space"]["T+5"]["possible_window_count"])

    def test_local_only_does_not_claim_underlying_driver_and_exposure_dedup(self):
        a,_=synthetic("A",[100-i*.1 for i in range(65)],92,guard="LOCAL_PRICE_ONLY_UNDERLYING_UNCONFIRMED",exposure="same")
        b,_=synthetic("B",[100-i*.1 for i in range(65)],92,exposure="same")
        a["_external_driver_triggers"]=[{"asset":"XYZ","direction":"SUPPORTIVE","as_of_collection_utc":"2026-12-30T01:59:00Z"}]
        r=ar.build_active_return_discovery([a,b],market_date=DAY)
        self.assertEqual(len(r["highlights"]),1)
        local=r["objects"][0]
        self.assertEqual(local["validation_status"],"LOCAL_PRICE_ONLY_UNDERLYING_UNCONFIRMED")
        self.assertNotIn("EXTERNAL_DRIVER",{p["path"] for p in local["paths"]})
        self.assertTrue(all(p["evidence"]["local_price_limitation"] for p in local["paths"]))

    def test_external_observation_after_cutoff_is_not_accepted(self):
        row,_=synthetic("D",[100-j*.1 for j in range(65)],92)
        row["_external_driver_triggers"]=[{"asset":"XYZ","direction":"SUPPORTIVE","as_of_collection_utc":"2026-12-30T02:01:00Z"}]
        r=ar.build_active_return_discovery([row],market_date=DAY)
        self.assertNotIn("EXTERNAL_DRIVER",{p["path"] for p in r["objects"][0]["paths"]})
        row["_external_driver_triggers"][0]["as_of_collection_utc"]="2026-12-30T01:59:00Z"
        r=ar.build_active_return_discovery([row],market_date=DAY)
        self.assertIn("EXTERNAL_DRIVER",{p["path"] for p in r["objects"][0]["paths"]})

    def test_independent_horizons_learning_and_same_anchor_exposure_dedup(self):
        row,_=synthetic("D",[100-j*.1 for j in range(65)],92,compression=.7)
        first=ar.build_active_return_discovery([row],market_date=DAY)
        obj=first["objects"][0]
        path="DEEP_ADJUSTMENT_REVERSAL"
        sig=obj["features"]["signature"]
        evidence=[{"code":"A","exposure_key":"same","features":{"signature":sig},"paths":[path],
                   "horizon":h,"anchor_market_date":"2026-12-10","target_market_date":"2026-12-24",
                   "endpoint_return_pct":r,"relative_return_pct":r,"mfe_pct":2,"mae_pct":-2,"winner":r>0,
                   "validated":True} for h,r in (("T+5",3),("T+10",-1))]
        repeated={**evidence[0],"code":"A2"};future={**evidence[0],"target_market_date":DAY}
        path_feedback={path:{"T+5":{"observed":20,"hits":10,"dates":["1","2","3"],"base_rate":.1},
                             "T+10":{"observed":20,"hits":1,"dates":["1","2","3"],"base_rate":.1}}}
        out=ar.build_active_return_discovery([row],market_date=DAY,path_feedback=path_feedback,
                                             historical_samples=[*evidence,repeated,future])
        e=next(p for p in out["objects"][0]["paths"] if p["path"]==path)["historical_evidence"]
        self.assertEqual(e["T+5"]["sample_count"],1)
        self.assertEqual(e["T+5"]["median_endpoint_return_pct"],3)
        self.assertEqual(e["T+10"]["median_endpoint_return_pct"],-1)
        self.assertIn(path,out["horizon_positive_edge_bonus_paths"]["T+5"])
        self.assertNotIn(path,out["horizon_positive_edge_bonus_paths"]["T+10"])

    def test_20d_relative_strength_discovery_not_60d_hard_gate_and_compression(self):
        # The recent positive20-day leg follows a much weaker 60-day history.
        rising=[100-i*.5 for i in range(45)]+[78+i*.15 for i in range(20)]
        lagging=[100-i*.2 for i in range(65)]
        r,_=synthetic("R",rising,rising[-1]+.2,compression=.82)
        l,_=synthetic("L",lagging,lagging[-1]-.2)
        out=ar.build_active_return_discovery([r,l],market_date=DAY)
        obj=out["objects"][0]
        self.assertLess(obj["features"]["completed_return_60d_pct"],0)
        self.assertIn("TREND_CONTINUATION",{p["path"] for p in obj["paths"]})
        self.assertIn("COMPRESSION_RELEASE",{p["path"] for p in obj["paths"]})

    def test_independent_historical_analog_can_find_previously_unmatched_object_for_one_horizon(self):
        # Flat short/medium structure meets no conventional active path;
        # known outcome signatures may still be a distinct Discovery lead.
        row,_=synthetic("UNMATCHED",[100]*65,100)
        empty=ar.build_active_return_discovery([row],market_date=DAY)
        self.assertFalse(empty["objects"][0]["paths"])
        self.assertEqual(empty["historical_analog_learning_status"],"UNKNOWN_NO_MATURE_TRACE")
        sig=empty["objects"][0]["features"]["signature"]
        base={"code":"P","exposure_key":"POS","features":{"signature":sig},"paths":[],
              "anchor_market_date":"2026-12-10","target_market_date":"2026-12-24","validated":True,
              "horizon":"T+5","winner":True,"endpoint_return_pct":4,"relative_return_pct":3,"mfe_pct":5,"mae_pct":-1}
        negative={**base,"code":"N","exposure_key":"NEG","features":{"signature":{}},"winner":False,
                  "endpoint_return_pct":-2,"relative_return_pct":-1}
        ten={**base,"horizon":"T+10","winner":False,"endpoint_return_pct":-1,"relative_return_pct":-2}
        future={**base,"code":"F","exposure_key":"FUTURE","target_market_date":DAY}
        result=ar.build_active_return_discovery([row],market_date=DAY,historical_samples=[base,negative,ten,future])
        o=result["objects"][0]
        self.assertEqual([p["path"] for p in o["paths"]],["HISTORICAL_ANALOG"])
        self.assertEqual(o["paths"][0]["horizons"],["T+5"])
        self.assertEqual(result["highlights"][0]["horizon"],"T+5")
        e=o["paths"][0]["historical_evidence"]["T+5"]["primary_support"]
        self.assertEqual(e["signature_name"],"TREND20_COMPLETED5")
        self.assertEqual(e["observed"],1)
        self.assertEqual(e["base_rate"],.5)
        self.assertEqual(e["maturity"],"LIMITED")
        self.assertIsNone(o["paths"][0]["historical_evidence"]["T+10"]["primary_support"])

    def test_full_priority_order_independent_display_limit_with_same_path_alternate(self):
        rows=[synthetic("D"+str(i),[100-j*(.03+.002*i) for j in range(65)],97-i*.2)[0] for i in range(30)]
        clone={**rows[0],"code":"CLONE","name":"Different fund, same exposure"}
        one=ar.build_active_return_discovery([*rows,clone],market_date=DAY,max_highlights=24)
        zero=ar.build_active_return_discovery([*rows,clone],market_date=DAY,max_highlights=0)
        self.assertEqual(one["priority_order"],zero["priority_order"])
        self.assertEqual(len(one["priority_order"]),30)
        self.assertEqual([r["code"] for r in one["highlights"]],[r["code"] for r in one["priority_order"][:24]])
        chosen=next(p for p in one["priority_order"] if p["exposure_key"]==rows[0]["exposure_key"])
        self.assertEqual(set([chosen["code"],*chosen["alternate_proxy_codes"]]),{"D0","CLONE"})
        self.assertNotIn("features",chosen)
