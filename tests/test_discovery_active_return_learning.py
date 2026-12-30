import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import discovery_history_maintenance as m


class DiscoveryLearningTests(unittest.TestCase):
    def test_zero_candidate_trace_matures_and_deduplicates_topic(self):
        dates=["2026-12-14","2026-12-15","2026-12-16","2026-12-17","2026-12-18","2026-12-21",
               "2026-12-22","2026-12-23","2026-12-24","2026-12-25","2026-12-28","2026-12-29"]
        day=dates[0]; stamp=day+"T14:00:00+08:00"
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); snap={"market_date":day}
            rel="data/market/snapshots/day.json"
            (root/Path(rel).parent).mkdir(parents=True)
            (root/rel).write_text(json.dumps(snap))
            objects=[]
            for code,exposure,paths in (("A","THEME1",["P"]),("B","THEME1",["P"]),("C","THEME2",[]),("D","THEME3",["Q"])):
                objects.append({"code":code,"exposure_key":exposure,"features":{"r5":1},
                    "paths":paths,"path_frontier":{"T+5":{"P":1}} if code=="A" else {},"validated":False,"candidate":False,"reason":"NO_HIGHLIGHT","is_holding":code=="C",
                    "quote_time_evidence":{"status":"DIRECTIONAL_ELIGIBLE","effective_market_time_beijing":stamp},"price":100})
            artifact={"market_date":day,"latest_snapshot":rel,"source_snapshot_identity":m.digest(snap),
                      "generated_at_beijing":stamp,"discovery":{"candidates":[],
                       "research_trace":{"coverage_status":"COMPLETE","objects":objects}}}
            self.assertEqual(m.record_first_seen(root,artifact),0)
            trace=m.archive(root,day)["research_trace"]
            self.assertEqual(next(iter(trace["nodes"].values()))["candidate_count"],0)
            self.assertEqual(len(trace["objects"]),4)
            self.assertEqual(trace["objects"]["A"]["latest"]["features"],{"r5":1})
            import copy
            compact=copy.deepcopy(artifact)
            self.assertEqual(m.compact_research_trace_for_publication(root,compact),"FULL_TRACE_READ_BACK_COMPACT_PUBLICATION")
            summary=compact["discovery"]["research_trace"]
            self.assertEqual(summary["archive_object_count"],4)
            self.assertNotIn("features",summary["objects"][0])
            self.assertEqual(m.record_first_seen(root,compact),0)
            self.assertEqual(m.archive(root,day)["research_trace"],trace)
            mismatch=copy.deepcopy(artifact);mismatch["discovery"]["research_trace"]["objects"][0]["features"]={"r5":7}
            self.assertEqual(m.compact_research_trace_for_publication(root,mismatch),"FULL_TRACE_RETAINED_ARCHIVE_READBACK_PENDING")
            self.assertEqual(mismatch["discovery"]["research_trace"]["objects"][0]["features"],{"r5":7})
            for i,date in enumerate(dates):
                p=m.archive(root,date) or {"market_date":date,"histories":{}}
                rates={"A":3,"B":2,"C":1}
                bars={code:{"close":100+i*r,"prev_close":100+max(0,i-1)*r,"high":100+i*r+1,"low":100+i*r-1,"amount":200 if code=="B" else 100}
                      for code,r in rates.items()}
                p["broad_close_reference"]={"bars":bars,"source_snapshot_digest":date}
                m.write_archive(root,date,p)
            with patch.object(m,"sessions",return_value=dates),patch.object(m,"verified_packet",side_effect=lambda root,day,p:p):
                m.observation_outcomes(root,dates[10])
                out=m.archive(root,day)["research_trace_outcomes"]
                self.assertEqual(out["T+5"]["observed_count"],2)
                self.assertEqual(out["T+5"]["unknown_codes"],["D"])
                self.assertEqual(out["T+5"]["candidate_count"],0)
                # The anchor-selected B cannot be replaced by A if B's
                # future close evidence is missing.
                window=dates[:6]
                byday=[dict(m.archive(root,d)["broad_close_reference"]["bars"]) for d in window]
                byday[-1].pop("B")
                partial=m._trace_outcome(trace,byday,day,window[-1],5,{},window,window[-1])
                self.assertEqual([v["code"] for v in partial["samples"]],["C"])
                self.assertIn("B",partial["unknown_codes"])
                history=[{"date":d,"_provider":"hithink_finance_history","close":100+i*2,
                           "open":100+i*2,"high":101+i*2,"low":99+i*2,"prev_close":100+max(0,i-1)*2}
                         for i,d in enumerate(window)]
                restored=m._trace_outcome(trace,byday,day,window[-1],5,{},window,window[-1],
                                          {window[-1]:{"histories":{"B":history}}})
                proxy=next(v for v in restored["samples"] if v["exposure_key"]=="THEME1")
                self.assertEqual(proxy["code"],"B")
                self.assertEqual(proxy["provider_history_proof"]["provider"],"hithink_finance_history")
                self.assertNotIn("B",restored["unknown_codes"])
                conflicting=[dict(v) for v in history];conflicting[0]["close"]=100.5
                bad=m._trace_outcome(trace,byday,day,window[-1],5,{},window,window[-1],
                                     {window[-1]:{"histories":{"B":conflicting}}})
                self.assertIn("B",bad["unknown_codes"])
                self.assertEqual({k:out["T+5"]["paths"]["P"][k] for k in ("observed","hits")},{"observed":1,"hits":1})
                self.assertEqual({k:out["T+5"]["frontier_paths"]["P"][k] for k in ("observed","hits")},{"observed":1,"hits":1})
                proxy=next(v for v in out["T+5"]["samples"] if v["exposure_key"]=="THEME1")
                self.assertEqual(proxy["code"],"B")
                self.assertEqual(proxy["proxy_control_codes"],["A"])
                self.assertEqual(next(v for v in out["T+5"]["samples"] if v["code"]=="C")["recognition_stage"],"HOLDING_RESEARCH_ONLY")
                self.assertEqual(m.load_mature_research_learning(root,dates[10])["samples"],[])
                learning=m.load_mature_research_learning(root,dates[11])
                self.assertEqual(learning["paths"]["P"]["T+5"]["observed"],1)
                self.assertEqual(learning["paths"]["P"]["T+5"]["evaluation_basis"],"ACTUAL_PATH_PRIORITY_FRONTIER")
                self.assertGreater(learning["paths"]["P"]["T+5"]["mean_relative_return_pct"],0)
                self.assertEqual(learning["paths"]["P"]["T+10"]["hits"],1)
                self.assertNotIn("Q",learning["paths"])
                self.assertEqual(len(learning["samples"]),4)
                self.assertTrue(all(x["relative_return_pct"] is not None for x in learning["samples"]))
                before=m.archive(root,day)
                m.observation_outcomes(root,dates[10])
                self.assertEqual(m.archive(root,day),before)
            # Rebase an earlier actual object sighting: retain first identity,
            # invalidate maturity receipt rather than apply old labels.
            earlier={**artifact,"generated_at_beijing":day+"T13:00:00+08:00","source_snapshot_identity":"earlier"}
            incoming=m._trace_packet(earlier,rel,"earlier",earlier["generated_at_beijing"],day)
            merged=m.merge_research_fields(m.archive(root,day),{"research_trace":incoming})
            self.assertEqual(merged["research_trace"]["objects"]["A"]["first"]["source_snapshot_identity"],"earlier")
            self.assertEqual(merged["research_trace_outcomes"],{})


class DiscoveryArchiveCodecTests(unittest.TestCase):
    def fixture(self, day="2026-12-30"):
        observation={"code":"A","formed_at_beijing":day+"T10:00:00+08:00","source_snapshot_identity":"node",
                     "features":{"r5":1,"nested":{"x":None,"value":3.125}},"reason":"真实证据"}
        trace={"nodes":{"node":{"formed_at_beijing":observation["formed_at_beijing"],"object_count":1}},
               "objects":{"A":{"first":observation,"latest":observation,"first_eligible":observation,
                              "first_paths":{"P":observation},"first_eligible_paths":{"P":observation},
                              "first_frontiers":{"F":observation},"first_formal_handoff":observation}}}
        return {"market_date":day,"histories":{"A":[{"date":day,"close":1}]},"research_trace":trace,
                "research_trace_outcomes":{"T+5":{"trace_digest":m.digest(trace),"status":"OBSERVED_TRACE_COHORT"}}}

    def test_lossless_pool_and_no_shared_mutation(self):
        import copy
        source=self.fixture()
        raw=copy.deepcopy(source)
        encoded=m.encode_archive_payload(source)
        self.assertEqual(source,raw)
        trace=encoded["research_trace"]
        self.assertEqual(len(trace["observation_pool"]),1)
        key=next(iter(trace["observation_pool"]))
        self.assertEqual(len(key),64)
        self.assertEqual(trace["objects"]["A"]["first_paths"]["P"],key)
        self.assertEqual(trace["objects"]["A"]["first_frontiers"]["F"],key)
        decoded=m.decode_archive_payload(encoded)
        self.assertEqual(decoded,source)
        self.assertEqual(m.digest(decoded["research_trace"]),source["research_trace_outcomes"]["T+5"]["trace_digest"])
        self.assertEqual(m.encode_archive_payload(encoded),encoded)
        decoded["research_trace"]["objects"]["A"]["first"]["features"]["nested"]["value"]=4
        self.assertEqual(decoded["research_trace"]["objects"]["A"]["latest"]["features"]["nested"]["value"],3.125)

    def test_bad_hash_reference_and_mapping_fail_explicitly(self):
        import copy
        source=self.fixture()
        encoded=m.encode_archive_payload(source)
        key=next(iter(encoded["research_trace"]["observation_pool"]))
        for label in ("pool","missing","mapping","format"):
            damaged=copy.deepcopy(encoded)
            trace=damaged["research_trace"]
            if label=="pool":trace["observation_pool"][key]["features"]["r5"]=2
            elif label=="missing":trace["objects"]["A"]["first"]="a"*64
            elif label=="mapping":trace["nodes"]["node"]["object_count"]=2
            else:trace["storage_format"]="UNKNOWN"
            with self.subTest(label=label),self.assertRaises(ValueError):
                m.decode_archive_payload(damaged)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);p=m.daily_path(root,source["market_date"]);p.parent.mkdir(parents=True)
            p.write_text(json.dumps(damaged))
            before=p.read_bytes()
            with self.assertRaises(ValueError):m.write_archive(root,source["market_date"],source)
            self.assertEqual(before,p.read_bytes())

    def test_legacy_and_encoded_concurrent_rebase_preserve_mature_digest(self):
        from scripts.pulse_history import merge_discovery_history_cache
        import copy
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); day="2026-12-30"
            source=self.fixture(day)
            target=m.daily_path(root,day);target.parent.mkdir(parents=True)
            target.write_text(json.dumps(source))  # legacy main
            incoming=root/"cached.json";m.write_archive_path(incoming,source)
            merge_discovery_history_cache(target,incoming)
            self.assertEqual(m.archive(root,day),source)
            self.assertEqual(json.loads(target.read_text())["research_trace"]["storage_format"],m.TRACE_STORAGE_FORMAT)
            prior=target.read_bytes();merge_discovery_history_cache(target,incoming)
            self.assertEqual(target.read_bytes(),prior)
            newer=copy.deepcopy(source)
            newer["research_trace"]["objects"]["B"]=copy.deepcopy(newer["research_trace"]["objects"]["A"])
            newer["research_trace"]["objects"]["B"]["first"]={**newer["research_trace"]["objects"]["B"]["first"],"code":"B"}
            m.write_archive_path(incoming,newer)
            merge_discovery_history_cache(target,incoming)
            result=m.archive(root,day)
            self.assertEqual(set(result["research_trace"]["objects"]),{"A","B"})
            self.assertEqual(result["research_trace_outcomes"],{})
            other=self.fixture("2026-12-29");m.write_archive_path(incoming,other)
            before=target.read_bytes()
            with self.assertRaisesRegex(ValueError,"market-date mismatch"):
                merge_discovery_history_cache(target,incoming)
            self.assertEqual(target.read_bytes(),before)
            missing=root/"new.json"
            merge_discovery_history_cache(missing,incoming)
            self.assertEqual(m.read_archive_path(missing),other)


if __name__=="__main__":unittest.main()
