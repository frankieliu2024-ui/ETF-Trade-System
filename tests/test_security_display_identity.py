import copy
import json
import tempfile
import unittest
from pathlib import Path

from scripts.security_display_identity import (
    confirmed_name, corrected_objects, normalize_name, verify_account_name_only, verify_applied,
)
from scripts.process_state_sync_request import refresh_confirmed_snapshot_metadata
from scripts.sync_formal_files import canonical_security_display


class DisplayIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.event_id = "fill-1"
        self.attr_id = "attr-1"
        self.parent = "account-1"
        self.source = "requests/live_snapshot/formal-20261231-143227__scheduled_review_completion.json"
        self.name = "信息安全ETF嘉实"
        self.attr = {
            "request_id": self.attr_id, "correction_type": "DECISION_ATTRIBUTION",
            "trade_event_id": self.event_id, "linked_decision_id": "FORMAL_COMPLETION:formal-20261231-143227",
            "provenance": {"source_decision": self.source, "parent_request_id": self.parent},
        }
        self.req = {
            "request_id": "name-1", "correction_type": "SECURITY_DISPLAY_NAME_CORRECTION",
            "source": "CHATGPT_USER_CONFIRMED_DISPLAY_NAME", "trade_event_id": self.event_id,
            "attribution_request_id": self.attr_id, "security_code": "159613", "canonical_name": self.name,
            "provenance": {"source_trade": "events/trades/fill-1.json",
                           "source_decision": self.source, "parent_request_id": self.parent},
        }
        self.account = {
            "account_snapshot_source_request_id": self.parent, "source": "CHATGPT_USER_BROKER_SCREENSHOT", "cash": 73754.56,
            "total_asset": 164293.56, "stock_market_value": 90538,
            "no_new_trade_observed": True, "exposure_pct": 31.1,
            "positions": [{"code": "159613", "name": "嘉实信安", "asset_type": "ETF",
                           "quantity": 5400, "market_value": 5027.4}],
            "confirmed_trades": [{"event_id": self.event_id, "code": "159613", "name": "嘉实信安",
                                  "side": "BUY", "quantity": 5400, "price": 0.928,
                                  "executed_at_beijing": "2026-12-31T14:38:49+08:00"}],
        }
        self.event = {**self.account["confirmed_trades"][0], "linked_decision_id": self.attr["linked_decision_id"]}
        self.source_request = {"request_id": self.parent, "market_date": "2026-12-31",
                               "source": "CHATGPT_USER_BROKER_SCREENSHOT",
                               "account_fact": {**copy.deepcopy(self.account),
                                                "screenshot_account_position_pct": 55.1}}
        self.source_request["account_fact"].pop("exposure_pct", None)
        for path, obj in {
            self.source: {"task_name": "ETF正式决策", "report_type": "ETF_FORMAL_DECISION",
                          "final_content": "【最终管理动作】\n信息安全ETF嘉实（159613）新建Trial"},
            "requests/trade_fact_correction/attr-1.json": self.attr,
            "requests/trade_fact_correction/name-1.json": self.req,
            "requests/account_sync/account-1.json": self.source_request,
            "data/state/account_fact.json": self.account,
        }.items():
            self.write(path, obj)

    def write(self, path, obj):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")

    def test_verified_name_preserves_broker_alias_and_economics(self):
        event, account, req = corrected_objects(self.root, self.event, self.attr)
        self.assertEqual(event["name"], self.name)
        self.assertEqual(event["broker_display_name"], "嘉实信安")
        self.assertEqual(account["positions"][0]["name"], self.name)
        self.assertEqual(account["confirmed_trades"][0]["quantity"], 5400)
        self.assertEqual(account["cash"], self.account["cash"])
        self.assertFalse(account["no_new_trade_observed"])
        self.assertEqual(account["trade_fact_as_of"], "2026-12-31")
        self.assertEqual(account["etf_trade_statement"]["confirmed_buy_count"], 1)
        self.assertIsNone(account["exposure_pct"])
        verify_account_name_only(self.account, account, req, self.root)
        self.write("data/state/account_fact.json", account)
        self.assertEqual(verify_applied(self.root, event, self.attr)["canonical_name"], self.name)
        self.assertEqual(normalize_name(self.root, event), event)
        self.assertEqual(canonical_security_display("159613", self.root), self.name + "（159613）")

    def test_legacy_action_is_bound_only_to_its_actual_fill(self):
        self.account["formal_action"] = {
            "decision_id": "old-decision", "last_executed_event_id": self.event_id,
            "execution_fact_ref": f"events/trades/{self.event_id}.json",
            "current_applicability": "NOT_CURRENT",
        }
        self.write("data/state/account_fact.json", self.account)
        _, after, req = corrected_objects(self.root, self.event, self.attr)
        self.assertEqual(after["formal_action"]["decision_id"], self.attr["linked_decision_id"])
        self.assertEqual(after["formal_action"]["current_applicability"], "NOT_CURRENT")
        self.assertEqual(after["confirmed_trades"][0]["linked_decision_id"], self.attr["linked_decision_id"])
        verify_account_name_only(self.account, after, req, self.root)

    def test_broker_etf_type_not_display_name_controls_replay(self):
        from scripts.confirmed_trade_facts import canonical_etf_trade_facts
        event = {**self.event, "execution_status": "EXECUTED", "amount": 5011.2,
                 "name": "嘉实信安"}
        self.write("events/trades/fill-1.json", event)
        facts = canonical_etf_trade_facts(self.root, [])
        self.assertEqual([x["event_id"] for x in facts], ["fill-1"])
        event["asset_type"] = "STOCK"
        self.write("events/trades/fill-1.json", event)
        self.assertEqual(canonical_etf_trade_facts(self.root, []), [])

    def test_historical_trade_does_not_mark_today_as_traded(self):
        supplied = copy.deepcopy(self.source_request["account_fact"])
        supplied["confirmed_trades"][0]["executed_at_beijing"] = "2026-12-30T14:38:49+08:00"
        result = refresh_confirmed_snapshot_metadata(copy.deepcopy(self.account), supplied, self.source_request)
        self.assertIsNone(result["no_new_trade_observed"])
        self.assertEqual(result["etf_trade_statement"]["confirmed_buy_count"], 0)

    def test_no_name_guess_and_invalid_evidence_rejected(self):
        self.assertEqual(confirmed_name(self.root, "159999"), "")
        self.assertEqual(normalize_name(self.root, {"code": "159999", "name": "简称"})["name"], "简称")
        self.req["canonical_name"] = "错误名称"
        self.write("requests/trade_fact_correction/name-1.json", self.req)
        with self.assertRaisesRegex(ValueError, "not present"):
            confirmed_name(self.root, "159613")

    def test_account_guard_rejects_economic_mutation(self):
        _, after, req = corrected_objects(self.root, self.event, self.attr)
        after["cash"] += 1
        with self.assertRaisesRegex(ValueError, "beyond confirmed"):
            verify_account_name_only(self.account, after, req, self.root)

    def test_no_trade_rows_do_not_prove_no_trades(self):
        supplied = copy.deepcopy(self.source_request["account_fact"])
        supplied.pop("confirmed_trades")
        result = refresh_confirmed_snapshot_metadata(copy.deepcopy(self.account), supplied, self.source_request)
        self.assertIsNone(result["no_new_trade_observed"])
        self.assertEqual(result["etf_trade_statement"]["status"], "SCOPE_UNCONFIRMED")

    def test_stale_batch_rejected(self):
        self.account["account_snapshot_source_request_id"] = "other"
        self.write("data/state/account_fact.json", self.account)
        with self.assertRaisesRegex(ValueError, "original current account batch"):
            corrected_objects(self.root, self.event, self.attr)

    def test_conflicting_confirmed_names_rejected(self):
        bad = {**self.req, "request_id": "name-2", "canonical_name": "其他名称"}
        self.write("requests/trade_fact_correction/name-2.json", bad)
        with self.assertRaises(ValueError):
            confirmed_name(self.root, "159613")


if __name__ == "__main__":
    unittest.main()
