import json
import tempfile
import unittest
from pathlib import Path
from datetime import datetime
from unittest.mock import patch
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"scripts"))
import market_quote_router as router
import tencent_quote
from formal_etf_opportunity_discovery import attach_formal_quotes
from state_manager import _extend_capital_comparison_with_discovery
from build_state_context import load_node_local_formal_discovery
from build_query_context import _same_node_persisted_formal_discovery


DAY="2026-12-30"

def dt(value):
    return datetime.fromisoformat(DAY+"T"+value+"+08:00")

def write(root,path,value):
    p=root/path;p.parent.mkdir(parents=True,exist_ok=True)
    p.write_text(json.dumps(value),encoding="utf-8")

def core(code,stamp="10:00:00"):
    return {"asset_class":"ETF","symbol":code,"quality_status":"PASS","freshness_status":"FRESH",
            "provider":"tencent_qq","provider_symbol":("sh" if code.startswith("5") else "sz")+code,
            "provider_timestamp_ms":int(dt(stamp).timestamp()*1000),"market_phase":"CONTINUOUS_MORNING",
            "as_of_beijing":dt(stamp).isoformat(),"captured_at_beijing":dt(stamp).isoformat(),"tradable":True,
            "open":1.0,"high":1.04,"low":.98,"close":1.02,"prev_close":1.0,"volume":100000,"amount":100000}

def direct(code,stamp="10:02:00",**changes):
    return {"provider_symbol":("sh" if code.startswith("5") else "sz")+code,
            "provider_timestamp_ms":int(dt(stamp).timestamp()*1000),"tradable":True,"trading_status":"TRADING",
            "open_price":1.0,"high_price":1.04,"low_price":.98,"last_price":1.02,"prev_price":1.0,
            "volume":100000,"turnover":100000,**changes}


class ScheduledDiscoveryFormalQuoteTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
        write(self.root,"config/market/a_share_trading_calendar_2026.json",
              {"coverage_start":"2026-12-01","coverage_end":"2027-12-31","closed_dates":[]})
        write(self.root,"config/runtime_policy.json",{"fresh_max_age_seconds":900})
        self.path="data/market/snapshots/2026-12-30_100015.json"
        self.snapshot={"market_date":DAY,"node":"live","market_phase":"CONTINUOUS_MORNING",
                       "captured_at_beijing":dt("10:00:15").isoformat(),"quality_status":"PASS","rows":[core("510300")]}
        write(self.root,self.path,self.snapshot)
        self.identity=router._snapshot_sha(self.snapshot)

    def route(self,codes,**kwargs):
        return router.build_scheduled_discovery_quote_context(self.root,self.snapshot,
            snapshot_path=self.path,snapshot_identity=self.identity,candidate_codes=codes,now=dt("10:03:00"),**kwargs)

    def artifact(self,codes):
        return {"market_date":DAY,"status":"READY","latest_valid_node":"live","latest_snapshot":self.path,
                "source_snapshot_identity":self.identity,"generated_at_beijing":dt("10:01:00").isoformat(),
                "discovery":{"candidates":[{"code":code,"historical_context":{"status":"SHORT_HISTORY_LIMITED" if code=="159851" else "READY"},
                    "discovery_spot":{"price":9.99}} for code in codes]}}

    def test_same_batch_core_plus_partial_fields_and_single_failure(self):
        calls=[]
        def fetch(symbols,timeout):
            calls.append(symbols[0])
            if symbols[0]=="159852.SZ":raise RuntimeError("object failure")
            code=symbols[0].split(".")[0]
            raw=direct(code,volume=None,turnover=None) if code=="159851" else direct(code)
            return {symbols[0]:raw}
        with patch.object(tencent_quote,"fetch_tencent_quotes",side_effect=fetch):
            r=self.route(["510300","159851","159852","159851"])
        self.assertCountEqual(calls,["159851.SZ","159852.SZ"])
        self.assertEqual(r["direct_provider_attempted"],2)
        out=attach_formal_quotes(self.artifact(["510300","159851","159852"]),r)
        items=out["discovery"]["candidates"]
        self.assertEqual([x["formal_quote_status"] for x in items],["READY","READY","UNAVAILABLE"])
        self.assertTrue(items[1]["formal_quote_evidence_fitness"]["executable_price"])
        self.assertEqual(set(items[1]["formal_quote"]["optional_quote_field_coverage"]["missing_fields"]),{"volume","amount"})
        self.assertNotEqual(items[1]["formal_quote"]["latest_price"],items[1]["discovery_spot"]["price"])
        ranking=_extend_capital_comparison_with_discovery({},out)["observation_eligibility_inputs"]
        self.assertEqual(ranking[1]["research_data_availability"],"SHORT_HISTORY_LIMITED")
        self.assertEqual(ranking[1]["data_availability"],"READY")
        self.assertEqual(ranking[2]["data_availability"],"UNAVAILABLE")
        self.assertEqual(out["formal_quote_coverage"],2)

    def test_stale_future_wrong_symbol_suspended_and_inconsistent_are_local(self):
        data={"159851":direct("159851","09:30:00"),"159852":direct("159852","10:04:00"),
              "159853":direct("159854"),"159854":direct("159854",tradable=False),
              "159855":direct("159855",low_price=2),"159856":direct("159856",turnover=0)}
        def fetch(symbols,timeout):return {symbols[0]:data[symbols[0].split(".")[0]]}
        with patch.object(tencent_quote,"fetch_tencent_quotes",side_effect=fetch):
            r=self.route(["510300",*data])
        self.assertEqual([q["symbol"] for q in r["quotes"]],["510300"])
        self.assertEqual(len(r["refresh_failures"]),len(data))
        self.assertNotIn("159851",[q["symbol"] for q in r["quotes"]])

    def test_no_network_in_historical_replay_or_invalid_binding(self):
        with patch.object(tencent_quote,"fetch_tencent_quotes") as fetch:
            r=self.route(["510300","159851"],allow_refresh=False)
            bad=router.build_scheduled_discovery_quote_context(self.root,self.snapshot,snapshot_path=self.path,
                snapshot_identity="0"*64,candidate_codes=["510300"],now=dt("10:03:00"))
        fetch.assert_not_called()
        self.assertEqual(len(r["quotes"]),1)
        self.assertEqual(bad["candidate_quote_binding"]["status"],"INVALID")
        self.assertFalse(bad["quotes"])

    def test_stale_or_foreign_same_code_cannot_shadow_bound_canonical_quote(self):
        q=self.route(["510300"],allow_refresh=False)
        a=attach_formal_quotes(self.artifact(["510300"]),q)
        wrong={**q["quotes"][0],"bound_snapshot_identity":"wrong","latest_price":9}
        b=attach_formal_quotes(a,{"quotes":[wrong],"generated_at_beijing":dt("10:04:00").isoformat()})
        self.assertEqual(b["discovery"]["candidates"][0]["formal_quote"]["latest_price"],1.02)
        expired=attach_formal_quotes(a,{"quotes":[],"generated_at_beijing":dt("10:17:00").isoformat()})
        expired_item=expired["discovery"]["candidates"][0]
        self.assertEqual(expired_item["formal_quote_status"],"UNAVAILABLE")
        self.assertEqual(expired_item["formal_quote_status_reason"],"EXECUTABLE_QUOTE_EXPIRED_BEFORE_CONSUMER")
        self.assertEqual(expired_item["formal_quote_invalidated_evidence"]["latest_price"],1.02)
        self.assertFalse(expired_item["formal_quote"])
        self.assertFalse(expired_item["formal_quote_evidence_fitness"]["executable_price"])

    def test_subsequent_consumer_batch_mismatch_rejected(self):
        current={"market_date":DAY,"latest_valid_node":"live","latest_snapshot":self.path}
        q=self.route(["510300"],allow_refresh=False)
        a=attach_formal_quotes(self.artifact(["510300"]),q)
        write(self.root,"data/state/formal_discovery_current.json",a)
        write(self.root,"data/state/query_context.json",{"formal_etf_discovery":{**a,"source_snapshot_identity":"wrong",
            "generated_at_beijing":dt("10:10:00").isoformat()}})
        self.assertEqual(load_node_local_formal_discovery(self.root,current)["source_snapshot_identity"],self.identity)
        self.assertEqual(_same_node_persisted_formal_discovery(self.root,current,"")["source_snapshot_identity"],self.identity)
        write(self.root,"data/state/formal_discovery_current.json",{**a,"source_snapshot_identity":"wrong"})
        self.assertIsNone(load_node_local_formal_discovery(self.root,current))
        self.assertIsNone(_same_node_persisted_formal_discovery(self.root,current,""))

    def test_verified_close_packet_independent_reference_never_executable(self):
        oldpath="data/market/snapshots/2026-12-30_154310.json"
        old={**self.snapshot,"node":"close","planned_time":"15:00","market_phase":"OUTSIDE_SESSION",
             "captured_at_beijing":dt("15:43:10").isoformat(),"effective_market_time_beijing":dt("15:00:00").isoformat()}
        write(self.root,oldpath,old)
        bar={"date":DAY,"_provider":"tencent_qq_verified_close_reference","effective_market_time_beijing":dt("15:00:00").isoformat(),
             "provider_observed_quote_time_beijing":dt("15:43:20").isoformat(),**{k:core("159851")[k] for k in ("open","high","low","close","volume","amount","prev_close")}}
        packet={"market_date":DAY,"source":"TENCENT_QQ","source_snapshot_as_of_beijing":old["captured_at_beijing"],
                "source_snapshot_digest":router._snapshot_sha(old),"bars":{"159851":bar}}
        write(self.root,"data/market/discovery_history/2026-12-30.json",{"market_date":DAY,"broad_close_reference":packet})
        closepath="data/market/snapshots/2026-12-30_191650.json"
        close={**old,"captured_at_beijing":dt("19:16:50").isoformat(),"rows":[]}
        write(self.root,closepath,close)
        args={"snapshot_path":closepath,"snapshot_identity":router._snapshot_sha(close),
              "candidate_codes":["159851","159852"],"now":dt("19:18:38"),"allow_refresh":False}
        r=router.build_scheduled_discovery_quote_context(self.root,close,**args)
        self.assertEqual(len(r["quotes"]),1)
        q=r["quotes"][0]
        self.assertEqual(q["freshness"],"SESSION_REFERENCE")
        self.assertFalse(q["evidence_fitness"]["executable_price"])
        self.assertEqual(q["source_snapshot_identity"],packet["source_snapshot_digest"])
        self.assertEqual(q["bound_snapshot_identity"],args["snapshot_identity"])
        self.assertEqual(q["data_time_beijing"],dt("15:00:00").isoformat())
        self.assertEqual(q["provider_observed_at_beijing"],dt("15:43:20").isoformat())
        write(self.root,oldpath,{**old,"different":True})
        self.assertFalse(router.build_scheduled_discovery_quote_context(self.root,close,**args)["quotes"])
