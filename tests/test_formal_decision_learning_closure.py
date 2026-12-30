from __future__ import annotations
import json
import tempfile
import unittest
from pathlib import Path

from scripts.research_decision_outcome import canonical_records, object_judgments, MarketEvidence, action
from scripts.build_research_contribution_audit import build
from scripts.build_post_market_review import refresh_decision_learning, load_intraday_formal_decision_index


class FormalDecisionLearningTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.write("config/market/a_share_trading_calendar_2026.json",{"coverage_start":"2026-01-01","coverage_end":"2027-12-31","closed_dates":["2027-01-01"]})
        self.write("data/state/CURRENT.json",{"market_date":"2026-12-30"})

    def write(self,path,data):
        p=self.root/path;p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text(json.dumps(data,ensure_ascii=False))
    def completion(self,id="trial-20261221-100000",text=None):
        text=text or "【ETF正式决策】2026-12-20 10:00 正式判断\n【当前正式判断】\n1. ETF（159565）新建Trial 5,000元。\n【全部实际持仓】\n2. ETF（159930）：持有100份、可卖数量0；继续持有。若跌破则全部退出。"
        self.write(f"requests/live_snapshot/{id}__scheduled_review_completion.json",{"report_type":"ETF_FORMAL_DECISION","source":"CURRENT_MAIN_LATEST_VALID_FIXED_PERIOD_FACTS","request_id":id,"requested_at_beijing":"2026-12-21T10:00:00+08:00","market_date":"2026-12-20","final_content":text})
        return text
    def snapshot(self,day,price,clock="15:05:00",node="close",suffix="",prev=1.0):
        stamp=f"{day}T{clock}+08:00"
        r={"symbol":"159565","quality_status":"PASS","asset_class":"ETF","open":price,"high":price,"low":price,"close":price,"volume":100,"amount":100,"prev_close":prev,"as_of_beijing":stamp}
        path=f"data/market/snapshots/{day}_{clock.replace(':','')}{suffix}.json"
        self.write(path,{"market_date":day,"node":node,"planned_time":"15:00" if node=="close" else "","captured_at_beijing":stamp,"quality_status":"PASS","rows":[r]})
        return path
    def test_completion_and_mirror_unique_and_business_date_not_stale_title(self):
        text=self.completion()
        self.write("events/reviews/formal_mirror.json",{"event_type":"FORMAL_DECISION_REPORT","decision_id":"mirror","reviewed_at_beijing":"2026-12-21T10:00:00+08:00","source_completion_path":"requests/live_snapshot/trial-20261221-100000__scheduled_review_completion.json","final_content":text})
        records,alias,conflicts=canonical_records(self.root)
        self.assertEqual(len(records),1);self.assertEqual(records[0]["market_date"],"2026-12-21")
        self.assertEqual(alias["mirror"],records[0]["decision_id"]);self.assertEqual(conflicts,[])
        self.assertEqual(load_intraday_formal_decision_index(self.root,"2026-12-21")["count"],1)
        objs={x["code"]:x for x in object_judgments(records[0],[])}
        self.assertEqual(objs["159565"]["action_class"],"BUY")
        self.assertEqual(objs["159930"]["action_class"],"HOLD")
    def test_exact_calendar_close_does_not_shift_missing_day_or_use_future_snapshot(self):
        self.completion()
        self.snapshot("2026-12-21",1.0,"09:55:00","live")
        self.snapshot("2026-12-21",1.5,"10:01:00","live") # future never used
        self.snapshot("2026-12-21",1.0)
        self.snapshot("2026-12-22",1.1)
        self.snapshot("2026-12-24",1.25,prev=1.2)
        self.snapshot("2026-12-28",1.3,prev=1.25)
        audit=build(self.root)
        path=self.root/"events/research/decision_outcomes/formal-completion-trial-20261221-100000.json"
        d=json.loads(path.read_text()); obj=next(x for x in d["object_outcomes"] if x["code"]=="159565")
        self.assertEqual(obj["start_price"],1)
        self.assertEqual(obj["horizons"]["T_plus_1"]["price_return_pct"],10)
        self.assertEqual(obj["horizons"]["T_plus_3"]["market_date"],"2026-12-24")
        self.assertEqual(obj["horizons"]["T_plus_5"]["market_date"],"2026-12-28")
        self.assertEqual(obj["horizons"]["T_plus_10"]["status"],"PENDING")
        self.assertEqual(audit["decision_attribution"]["total_decisions"],1)
        before=path.read_bytes()
        build(self.root);self.assertEqual(path.read_bytes(),before)
    def test_conflicting_close_is_not_numeric_return(self):
        self.completion();self.snapshot("2026-12-21",1,"09:55:00","live")
        self.snapshot("2026-12-22",1.1)
        self.snapshot("2026-12-22",1.5,"19:05:00")
        result=build(self.root)
        d=json.loads((self.root/"events/research/decision_outcomes/formal-completion-trial-20261221-100000.json").read_text())
        obj=next(x for x in d["object_outcomes"] if x["code"]=="159565")
        self.assertEqual(obj["horizons"]["T_plus_1"]["status"],"DATA_MISSING")
    def test_available_zero_not_position_zero_and_conditional_not_buy(self):
        self.assertEqual(action("持有100份、可卖数量0；继续持有。若转弱则全部退出。"),"HOLD")
        self.assertEqual(action("实际持有数量为0，不形成退出对象"),"NOT_HELD")
        self.assertEqual(action("当前选择继续验证原对象而非并行新建Trial"),"NO_DEPLOYMENT")
        self.assertEqual(action("新建Trial 5,000元"),"BUY")
        self.assertIsNone(action("若明日新建Trial"))
    def test_close_only_refresh_and_new_existing_review_context_fields(self):
        self.completion()
        current={"market_date":"2026-12-30","latest_snapshot":"data/market/snapshots/close.json"}
        self.assertEqual(refresh_decision_learning(self.root,current,{"verified_session_close":False})["status"],"NOT_MATURE_CLOSE")
        self.assertFalse((self.root/"data/state/research_contribution_audit.json").exists())
        result=refresh_decision_learning(self.root,current,{"verified_session_close":True})
        self.assertEqual(result["status"],"READY")
        audit=json.loads((self.root/"data/state/research_contribution_audit.json").read_text())
        self.assertEqual(audit["decision_learning"]["outcome_file_count"],1)
        feedback=json.loads((self.root/"data/state/research_master_candidates.json").read_text())
        self.assertIs(feedback["automatic_master_update"],False)
        self.assertEqual(feedback["current_inventory"]["canonical_formal_decisions"],1)
        self.assertEqual(feedback["candidates"],[])

    def test_candidate_and_observation_are_not_the_same_no_deployment(self):
        text="【当前正式判断】\n本节点不新增Trial或Confirm。\n【全市场发现】\n候选ETF（159565）。\n【观察ETF】\n继续保留ETF（159930）。"
        self.completion(text=text)
        records,_,_=canonical_records(self.root)
        rows={x["code"]:x for x in object_judgments(records[0],[])}
        self.assertEqual(rows["159565"]["action_class"],"NO_DEPLOYMENT_NODE_LEVEL")
        self.assertEqual(rows["159930"]["action_class"],"OBSERVE")

    def test_repeated_body_distinct_run_id_is_not_independent_research_sample(self):
        text=self.completion()
        self.completion(id="other-20261221-100000",text=text)
        records,_,_=canonical_records(self.root)
        self.assertEqual(len(records),2)
        self.assertTrue(all(r["repeated_body_identity_count"]==2 for r in records))
        audit=build(self.root)
        self.assertEqual(audit["decision_learning"]["repeated_body_records"],2)
        self.assertEqual(audit["decision_learning"]["unique_object_date_action_count"],2)

    def test_same_close_published_learning_handoff_repairs_only_summary(self):
        from scripts.build_state_context import refresh_published_learning_summary
        from scripts.runtime_self_heal import derived_learning_handoff_drift
        current={"market_date":"2026-12-30","latest_valid_node":"close","latest_snapshot":"data/market/snapshots/close.json","account_snapshot_id":"acct-1"}
        self.write("data/state/CURRENT.json",current)
        self.write("data/state/decision_context.json",{"current":current,"holding_risk_reviews":[{"code":"159565"}],"research_evidence":{"active_return_evidence":{"keep":True},"research_contribution_audit":{"decision_attribution":{"total_decisions":37}}}})
        self.completion()
        learning=refresh_decision_learning(self.root,current,{"verified_session_close":True})
        self.assertEqual(learning["status"],"READY")
        self.assertTrue(derived_learning_handoff_drift(current,root=self.root))
        result=refresh_published_learning_summary(self.root)
        self.assertEqual(result["decision_count"],1);self.assertEqual(result["status"],"READY")
        context=json.loads((self.root/"data/state/decision_context.json").read_text())
        self.assertEqual(context["holding_risk_reviews"],[{"code":"159565"}])
        self.assertEqual(context["research_evidence"]["active_return_evidence"],{"keep":True})
        self.assertFalse(derived_learning_handoff_drift(current,root=self.root))
        self.assertFalse(refresh_published_learning_summary(self.root)["changed"])
        # Same prior audit must never overwrite a newer account/snapshot context.
        newer=dict(current,account_snapshot_id="acct-2")
        self.write("data/state/CURRENT.json",newer)
        before=(self.root/"data/state/decision_context.json").read_bytes()
        self.assertEqual(refresh_published_learning_summary(self.root)["status"],"DECISION_CONTEXT_BATCH_MISMATCH")
        self.assertEqual((self.root/"data/state/decision_context.json").read_bytes(),before)
