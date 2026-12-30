from __future__ import annotations
import json
import tempfile
import unittest
from pathlib import Path
from scripts.historical_case_closure import (
    validate, read_receipt, audited_item, projected_remark, exact_prior_case_owner, identity_digest,
    receipt_digest,
)
from scripts.decision_trade_link import resolve_link, completion_action_matches

ROOT=Path(__file__).resolve().parents[1]

class HistoricalCaseClosureTests(unittest.TestCase):
    def test_current_receipt_binds_all_original_rows_and_dependent_exit(self):
        receipt=read_receipt(ROOT)
        if not receipt:self.skipTest("historical receipt not present in isolated fixture")
        items,errors=validate(ROOT)
        self.assertEqual(errors,[])
        self.assertEqual(len(items),84)
        self.assertEqual(receipt["original_pending_count"],83)
        self.assertEqual(receipt["dependent_exit_count"],1)
        self.assertEqual(sum(bool(x["case_allocations"]) for x in items.values()),73)
        self.assertEqual(sum(not x["case_allocations"] for x in items.values()),11)
        self.assertEqual(sum(x["original_linked_decision_id"]!=x["effective_decision_id"] for x in items.values()),17)
        row=items["broker-trade-20261125-159941-SELL-12200-1.505"]
        self.assertEqual({x["case_id"]:x["allocation_quantity"] for x in row["case_allocations"]},{"CASE-20260713-01":9300,"CASE-20260813-03":2900})
        self.assertIn("CASE_ALLOCATIONS",projected_remark(row))
        self.assertEqual(items["broker-trade-20261223-134235-159327-chatgpt"]["action_alignment"],"VERIFIED_EXIT_ONLY_OPENING_NONFORMAL")
        self.assertTrue(receipt_digest(ROOT))

    def test_historical_exclusion_never_relinks_old_source(self):
        receipt=read_receipt(ROOT)
        if not receipt:self.skipTest("historical receipt not present")
        eid="broker-buy-20261211-002300-2900-6.700"
        event=json.loads((ROOT/"events/trades"/(eid+".json")).read_text())
        self.assertIsNone(event["linked_decision_id"])
        self.assertEqual(resolve_link(ROOT,event,"FORMAL_COMPLETION:formal-20261211-143424")[0],"")
        self.assertIsNotNone(audited_item(ROOT,event))
        with self.assertRaises(ValueError):audited_item(ROOT,{**event,"quantity":event["quantity"]+1})
        self.assertEqual(identity_digest(event),identity_digest({**event,"fee_amount":7,"fee_status":"CONFIRMED"}))

    def test_actual_current_continuations_have_exact_quantity_proof(self):
        text=(ROOT/"ETF交易复盘与经验库_2026.md").read_text()
        for eid,case in [("broker-trade-20261228-144400-513630-buy-6300-v2","CASE-20261223-01"),("broker-trade-20261229-134235-159530-sell-v1","CASE-20261221-01")]:
            p=ROOT/"events/trades"/(eid+".json")
            if not p.exists():continue
            e=json.loads(p.read_text())
            self.assertEqual(exact_prior_case_owner(ROOT,e,text),case)

    def test_action_grammar_keeps_valid_recommendation_and_refuses_denial(self):
        e={"code":"159001","side":"BUY","name":"测试ETF"}
        for clause in ("159001：建议新建5,000元Trial，不自动下单。","159001：建议Trial 5,000元，实际新增部署0元。","159001：继续持有；确认新增10,000元，非自动订单。"):
            self.assertTrue(completion_action_matches("【最终管理动作】\n"+clause,e))
        for clause in ("159001：继续持有，不追加。","159001：不升级Confirm。","159001：暂不新增Trial。\n159002：新建Trial5,000元。"):
            self.assertFalse(completion_action_matches("【最终管理动作】\n"+clause,e))
        self.assertTrue(completion_action_matches("【最终管理动作】\n159001退出9,100份，159002退出11,700份；实际成交尚未确认。",{**e,"side":"SELL"}))

    def test_new_trade_without_explicit_reference_cannot_inherit_prior(self):
        with tempfile.TemporaryDirectory() as tmp:
            r=Path(tmp);p=r/"events/decisions";p.mkdir(parents=True)
            (p/"old.json").write_text(json.dumps({"decision_id":"old","decision_time_beijing":"2026-12-29T10:00:00+08:00","candidate_code":"159001","formal_decision":{"action":"买入159001"}}),encoding="utf-8")
            event={"event_id":"new-fill","code":"159001","side":"BUY","executed_at_beijing":"2026-12-30T10:00:00+08:00","confirmed_at_beijing":"2026-12-30T15:30:00+08:00"}
            self.assertEqual(resolve_link(r,event)[0],"")
            # Later decision must never bind to earlier execution even if broker
            # confirmation arrived after that decision.
            (p/"future.json").write_text(json.dumps({"decision_id":"future","decision_time_beijing":"2026-12-30T14:00:00+08:00","candidate_code":"159001","formal_decision":{"action":"买入159001"}}),encoding="utf-8")
            self.assertEqual(resolve_link(r,event,"future")[0],"")
