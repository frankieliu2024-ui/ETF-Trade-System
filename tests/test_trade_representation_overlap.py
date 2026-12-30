import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from scripts.trade_representation_overlap import (
    validate, read, key, canonical_alias, filter_and_guard, ambiguity_groups, apply
)
from scripts.historical_case_closure import validate as validate_case, receipt_digest
from scripts import process_state_sync_request as sync

ROOT=Path(__file__).resolve().parents[1]
def event(eid,qty,**kwargs):
    return {"event_id":eid,"code":"601899","side":"BUY","quantity":qty,"price":24.42,
            "executed_at_beijing":"2026-11-18T14:47:55+08:00","execution_status":"EXECUTED",**kwargs}

class RepresentationTest(unittest.TestCase):
    def test_actual_evidence_retirement_and_old_case_receipt_still_valid(self):
        r=read(ROOT)
        if not r:self.skipTest("resolution not present")
        self.assertEqual(validate(ROOT),r)
        self.assertEqual(len(validate_case(ROOT)[0]),84)
        self.assertEqual(validate_case(ROOT)[1],[])
        retired=json.loads((ROOT/"events/trades"/(r["retired_event_id"]+".json")).read_text())
        self.assertEqual(retired["execution_status"],"SUPERSEDED")
        self.assertEqual(retired["amount"],7326)
        self.assertEqual(canonical_alias(ROOT,event("new-local-alias",300)),r["retired_event_id"])
        self.assertEqual(filter_and_guard(ROOT,[event("new-local-alias",300)]),[])
        with self.assertRaises(ValueError):canonical_alias(ROOT,event("new-local-alias",300,fee_amount=1))
        with self.assertRaises(ValueError):canonical_alias(ROOT,event(r["retired_event_id"],301))
        with self.assertRaises(ValueError):canonical_alias(ROOT,event("new-local-alias",300,broker_execution_id="distinct"))
        events=[json.loads(p.read_text()) for p in (ROOT/"events/trades").glob("*.json")]
        self.assertEqual(sync.resolve_published_broker_fill(event("new-local-alias",300),events),r["retired_event_id"])
        with self.assertRaises(ValueError):sync.resolve_published_broker_fill(event("new-local-alias",300),[e for e in events if e["event_id"]!=r["component_event_ids"][0]])
        self.assertEqual(apply(ROOT,r),r)
        for evidence in r["evidence"]:
            if evidence["role"] not in {"original_split","later_summary_1","later_summary_2"}:continue
            req=json.loads((ROOT/evidence["path"]).read_text())
            original=sync._request_trade_events(req)
            remaining=filter_and_guard(ROOT,original)
            relevant=[x for x in remaining if x.get("code")=="601899"]
            self.assertEqual(len(relevant),2 if evidence["role"]=="original_split" else 0)
            for trade in original:
                if trade.get("code")=="601899":
                    self.assertTrue(sync.resolve_published_broker_fill(trade,events))

    def test_ambiguity_both_orders_and_independent_original_split(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);directory=root/"events/trades";directory.mkdir(parents=True)
            a,b,c=event("a",100),event("b",200),event("c",300)
            self.assertEqual(filter_and_guard(root,[a,b]),[a,b])
            with self.assertRaises(ValueError):filter_and_guard(root,[a,b,c])
            for e in (a,b):(directory/(e["event_id"]+".json")).write_text(json.dumps(e))
            with self.assertRaises(ValueError):filter_and_guard(root,[c])
            self.assertEqual(filter_and_guard(root,[event("alias-a",100)]),[event("alias-a",100)])
            self.assertEqual(filter_and_guard(root,[event("later",300,executed_at_beijing="2026-11-18T14:47:56+08:00")])[0]["event_id"],"later")
            for p in directory.glob("*.json"):p.unlink()
            (directory/"c.json").write_text(json.dumps(c))
            with self.assertRaises(ValueError):filter_and_guard(root,[a])
            with self.assertRaises(ValueError):filter_and_guard(root,[a,b])
            self.assertEqual(len(ambiguity_groups([a,b,c])),1)
            self.assertEqual(ambiguity_groups([a,b]),[])
