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


from scripts.decision_trade_link import latest_formal_completion
from scripts import state_manager as state, discovery_history_maintenance as history
from scripts import discovery_active_return as active, lifecycle_state as lifecycle
from scripts import build_phase4_automation as phase4

class ActiveReturnSystemClosureTests(unittest.TestCase):
    def test_latest_frozen_identity_not_account_mirror_and_pit_cutoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / 'requests/live_snapshot'
            folder.mkdir(parents=True)
            for key, stamp in [('a','2026-12-30T10:00:00+08:00'), ('b','2026-12-30T14:25:00+08:00')]:
                (folder / (key + '__scheduled_review_completion.json')).write_text(json.dumps({
                    'request_id':key,'requested_at_beijing':stamp,'report_type':'ETF_FORMAL_DECISION',
                    'final_content':'frozen '+key,'source':'CHATGPT_DIRECT_GITHUB_CONTENTS_WRITER'}))
            latest = latest_formal_completion(root,'2026-12-30')
            self.assertEqual(latest['decision_id'],'FORMAL_COMPLETION:b')
            self.assertEqual(latest_formal_completion(root,'2026-12-30T11:00:00+08:00')['decision_id'],'FORMAL_COMPLETION:a')
            account = {'updated_at':'2026-12-30T15:53:00+08:00',
                       'formal_action':{'decision_id':'old','decision_time':'2026-09-29T09:04:12+08:00','action':'BUY'}}
            projected = state.build_formal_action_summary(account,latest)
            self.assertEqual(projected['decision_id'],'FORMAL_COMPLETION:b')
            self.assertNotIn('action',projected)
            self.assertEqual(projected['execution_status'],'UNKNOWN')
            self.assertEqual(state.build_point_in_time_summary({},account,{},'',latest)['latest_formal_decision_time'],latest['decision_time'])
            trigger = phase4._build_trigger({},account,{}, {}, {}, {}, {}, latest)
            self.assertEqual(trigger['previous_decision_id'],'FORMAL_COMPLETION:b')
            self.assertEqual(account['formal_action']['decision_id'],'old')

    def test_independent_labels_preserve_relative_leader_in_down_market(self):
        labels=history.research_objectives({'endpoint_return_pct':-2,'relative_leader':True,
                                            'mfe_pct':3,'mae_pct':-1})
        self.assertFalse(labels['positive_endpoint'])
        self.assertTrue(labels['relative_leader'])
        self.assertTrue(labels['favorable_excursion'])
        self.assertIsNone(history.research_objectives({})['favorable_excursion'])
        self.assertTrue(active._objective_label({'endpoint_return_pct':-2,'relative_leader':True},'relative_leader'))

    def test_structured_security_code_alias_requires_exact_frozen_quote(self):
        quote = "信息安全ETF嘉实（159613）新建Trial 5,000元。"
        body = "【ETF正式决策】2026-12-31 14:32 正式判断\n【全市场发现】\n科技组参与比较。\n" + quote
        item = {"security_code": "159613", "action_class": "BUY", "source_text": quote}
        record = {"content": body, "event": {"fact_summary": {"research_decision_objects": [item]}}}
        rows = {x["code"]: x for x in object_judgments(record, [])}
        self.assertIn("EXPLICIT_FROZEN_OBJECT", rows["159613"]["roles"])
        self.assertEqual(rows["159613"]["action_class"], "BUY")
        item["code"] = "562570"
        rows = {x["code"]: x for x in object_judgments(record, [])}
        self.assertNotIn("EXPLICIT_FROZEN_OBJECT", rows.get("159613", {}).get("roles", []))
        item.pop("code")
        item["source_text"] = "不存在的159613新建Trial。"
        rows = {x["code"]: x for x in object_judgments(record, [])}
        self.assertNotIn("EXPLICIT_FROZEN_OBJECT", rows.get("159613", {}).get("roles", []))

    def test_explicit_frozen_hypothesis_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); folder=root/'requests/live_snapshot'; folder.mkdir(parents=True)
            quote='123456 买入试验；收益假设为需求修复；失效条件为订单回落'
            content=quote
            item={'request_id':'r1','requested_at_beijing':'2026-12-30T10:00:00+08:00',
                  'report_type':'ETF_FORMAL_DECISION','final_content':content,
                  'fact_summary':{'research_decision_objects':[{'code':'123456','action_class':'BUY',
                    'source_text':quote,'hypothesis':'需求修复','invalidation_condition':'订单回落'}]}}
            (folder/'r1__scheduled_review_completion.json').write_text(json.dumps(item,ensure_ascii=False))
            fill={'event_id':'f1','side':'BUY','code':'123456','lifecycle':'Trial',
                  'linked_decision_id':'FORMAL_COMPLETION:r1'}
            decisions=lifecycle._completion_trial_decisions(root,[fill])
            self.assertTrue(decisions[0]['hypothesis_id'].startswith('HYP_'))
            self.assertEqual(decisions[0]['hypothesis_evidence']['hypothesis'],'需求修复')
            obj=item['fact_summary']['research_decision_objects'][0]
            obj['security_code']=obj.pop('code')
            (folder/'r1__scheduled_review_completion.json').write_text(json.dumps(item,ensure_ascii=False))
            self.assertTrue(lifecycle._completion_trial_decisions(root,[fill])[0]['hypothesis_id'].startswith('HYP_'))
            obj['code']='654321'
            (folder/'r1__scheduled_review_completion.json').write_text(json.dumps(item,ensure_ascii=False))
            self.assertIsNone(lifecycle._completion_trial_decisions(root,[fill])[0]['hypothesis_id'])
            obj.pop('code')
            obj['invalidation_condition']='不存在'
            (folder/'r1__scheduled_review_completion.json').write_text(json.dumps(item,ensure_ascii=False))
            self.assertIsNone(lifecycle._completion_trial_decisions(root,[fill])[0]['hypothesis_id'])

    def test_research_evidence_is_object_bound_and_not_from_future(self):
        from scripts.build_research_contribution_audit import _normalize_used
        rows=[{'evidence_id':'e1','security_code':'123456','decision_effect':'ENHANCE',
               'evidence_as_of_beijing':'2026-12-30T09:59:00+08:00'},
              {'evidence_id':'e2','security_code':'123456','decision_effect':'WEAKEN',
               'evidence_as_of_beijing':'2026-12-30T10:01:00+08:00'}]
        status,used,warnings=_normalize_used(rows,'2026-12-30T10:00:00+08:00')
        self.assertEqual(status,'EXPLICIT')
        self.assertEqual([r['evidence_id'] for r in used],['e1'])
        self.assertEqual(used[0]['security_code'],'123456')
        self.assertTrue(warnings)

    def test_relative_only_analog_can_enter_research(self):
        samples=[
            {'anchor_market_date':'2026-12-01','target_market_date':'2026-12-08','horizon':'T+5',
             'code':'111111','exposure_key':'A','validated':True,'winner':False,'relative_leader':True,
             'endpoint_return_pct':-1,'relative_return_pct':2,'mfe_pct':1,'mae_pct':-1,
             'features':{'signature':{'trend_20':'NEG','short_trend':'NEG'}}},
            {'anchor_market_date':'2026-12-01','target_market_date':'2026-12-08','horizon':'T+5',
             'code':'222222','exposure_key':'B','validated':True,'winner':False,'relative_leader':False,
             'endpoint_return_pct':-5,'relative_return_pct':-2,'mfe_pct':0,'mae_pct':-5,
             'features':{'signature':{'trend_20':'POS','short_trend':'POS'}}}]
        index,base=active._build_analog_index(samples,'2026-12-30')
        obj={'features':{'signature':{'trend_20':'NEG','short_trend':'NEG'}},'paths':[]}
        result=active._analog_for_object(obj,index,base)
        self.assertEqual(result['T+5']['status'],'POSITIVE_OBSERVED_EDGE_RESEARCH_ONLY')
        self.assertLess(result['T+5']['primary_support']['median_endpoint_return_pct'],0)
        self.assertGreater(result['T+5']['primary_support']['objective_edges']['relative_leader'],0)
