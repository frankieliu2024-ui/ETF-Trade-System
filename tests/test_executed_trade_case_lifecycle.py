import re
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from scripts import build_execution_reconciliation as reconciliation
from scripts import check_system_consistency as consistency
from scripts import process_state_sync_request as state_sync


class ExecutedTradeCaseLifecycleTests(unittest.TestCase):
    def test_unverified_opening_trade_cannot_supply_case_to_later_confirm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "events/trades").mkdir(parents=True)
            (root / "events/reviews").mkdir(parents=True)
            exp = root / "ETF交易复盘与经验库_2026.md"
            exp.write_text(
                "### 2.1 2026-07-13以来完整证券成交索引\n"
                "|日期时间|标的|代码|动作|数量|成交价|成交本金|实际费用|资金发生额|归属/备注|\n"
                "|2026-11-18 14:40:03|红利ETF|159307|买入|4,600|1.076|4,949.60|待确认|-4,949.60|"
                "CASE归属待核验（下列为历史标注）；CASE-20261113-04；Trial| <!-- TRADE_EVENT:old -->\n"
                "### 2.2 银证转账与非交易现金流水\n"
                "<!-- AUTO_CASE_DETAILS_START -->\n### 2.3 CASE-20261113-04：银行ETF（159253）\n"
                "- 成交事件：other\n<!-- AUTO_CASE_DETAILS_END -->\n## 3. 历史研究与专项回测\n",
                encoding="utf-8",
            )
            old = {"event_id":"old","code":"159307","name":"红利ETF","side":"BUY","lifecycle":"Trial",
                   "quantity":4600,"price":1.076,"amount":4949.6,"confirmed_at_beijing":"2026-11-18T14:40:03+08:00",
                   "executed_at_beijing":"2026-11-18T14:40:03+08:00","linked_decision_id":"FORMAL_COMPLETION:old",
                   "execution_status":"EXECUTED"}
            later = {**old, "event_id":"new","lifecycle":"Confirm","confirmed_at_beijing":"2026-12-17T10:03:50+08:00",
                     "executed_at_beijing":"2026-12-17T10:03:50+08:00","linked_decision_id":"FORMAL_COMPLETION:new"}
            for x in (old, later):
                (root / "events/trades" / f"{x['event_id']}.json").write_text(json.dumps(x),encoding="utf-8")
            with patch.object(state_sync,"ROOT",root), patch.object(state_sync,"EXPERIENCE",exp), patch.object(consistency,"ROOT",root):
                self.assertEqual(consistency._transaction_index_mappings_for_event(old), [])
                self.assertNotIn("new",consistency._canonical_case_mappings())
                self.assertEqual(state_sync._normalize_executed_trade_case_mapping({}, "2026-12-17")["case_mapping"]["existing_case_updates"],[])
                before=exp.read_text()
                state_sync.sync_experience_transaction_index(old)
                first=exp.read_text()
                state_sync.sync_experience_transaction_index(old)
                self.assertEqual(first,exp.read_text())
                self.assertIn("CASE归属待核验",first)
                self.assertEqual(first.count("TRADE_EVENT:old"),1)
                self.assertEqual(first.count("### 2.3 CASE-20261113-04"),1)
                self.assertNotIn("CASE-20261118-01", first)
                self.assertIn("TRADE_EVENT:old",before)

    def test_historical_pending_requires_exact_fill_before_cutoff(self):
        event = {"event_id":"x","code":"159307","side":"BUY","quantity":10000,"price":1.077,
                 "execution_status":"EXECUTED","execution_date":"2026-12-17","confirmed_at_beijing":"2026-12-17T11:54:00+08:00"}
        row="|2026-12-17 10:03:50|测试ETF|159307|买入|10,000|1.077|10,770.00|待确认|-10,770.00|CASE归属待核验（无已核实编号）；Confirm| <!-- TRADE_EVENT:x -->"
        indexed = consistency._pending_case_rows(row)
        self.assertTrue(consistency._is_verified_legacy_case_gap(event,indexed["x"]))
        self.assertFalse(consistency._is_verified_legacy_case_gap({**event,"quantity":9999},indexed["x"]))
        self.assertFalse(consistency._is_verified_legacy_case_gap({**event,"confirmed_at_beijing":"2027-01-04T11:54:00+08:00"},indexed["x"]))
        self.assertEqual(consistency._pending_case_rows(row+"\n"+row),{})

    def test_exact_review_replaces_stale_historical_case_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exp = root/"ETF交易复盘与经验库_2026.md"
            data = {"existing_case_updates":[{"trade_event_id":"x","case_id":"CASE-20261217-01"}]}
            (root/"events/reviews").mkdir(parents=True)
            (root/"events/reviews/2026-12-17.json").write_text(json.dumps({"review":{"case_mapping":data}}),encoding="utf-8")
            exp.write_text(
                "|日期时间|标的|代码|动作|数量|成交价|成交本金|实际费用|资金发生额|归属/备注|\n"
                "|2026-12-17 10:03:50|ETF|159307|买入|100|1.077|107.70|待确认|-107.70|CASE归属待核验（下列为历史标注）；CASE-20261113-04；Confirm| <!-- TRADE_EVENT:x -->\n"
                "### 2.2 银证转账与非交易现金流水\n### 2.3 CASE-20261217-01：正式归属\n",
                encoding="utf-8",
            )
            with patch.object(state_sync,"ROOT",root),patch.object(state_sync,"EXPERIENCE",exp):
                state_sync.sync_experience_case_mapping_index({"case_mapping":data})
                once=exp.read_text()
                state_sync.sync_experience_case_mapping_index({"case_mapping":data})
            self.assertEqual(once,exp.read_text())
            self.assertIn("[CASE-20261217-01](#case-20261217-01)",once)
            self.assertNotIn("CASE-20261113-04",once)
            self.assertEqual(once.count("TRADE_EVENT:x"),1)

    def test_archived_index_cross_year_continuation_replays_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "events/trades").mkdir(parents=True)
            exp = root / "ETF交易复盘与经验库_2026.md"
            exp.write_text(
                "### 2.1 2026-07-13以来完整证券成交索引\n"
                "|日期时间|标的|代码|动作|数量|成交价|成交本金|实际费用|资金发生额|归属/备注|\n"
                "|2026-12-31 14:59:00|旧ETF|159307|买入|100|1.100|110.00|待确认|-110.00|CASE-20261231-01| <!-- TRADE_EVENT:old -->\n"
                "|2027-01-04 09:40:00|旧ETF|159307|卖出|100|1.100|110.00|待确认|110.00|CASE-20261231-01| <!-- TRADE_EVENT:old-exit -->\n"
                "|2027-01-04 10:03:00|测试ETF|159307|买入|100|1.100|110.00|待确认|-110.00|CASE-20270104-01| <!-- TRADE_EVENT:jan -->\n"
                "|2027-01-05 10:03:00|测试ETF|159307|卖出|100|1.100|110.00|待确认|110.00|待确认| <!-- TRADE_EVENT:jan-cont -->\n"
                "### 2.2 银证转账与非交易现金流水\n",
                encoding="utf-8",
            )
            event = {
                "event_id":"jan-cont", "execution_status":"EXECUTED", "code":"159307",
                "executed_at_beijing":"2027-01-05T10:03:00+08:00", "confirmed_at_beijing":"2027-01-05T15:10:00+08:00",
                "linked_decision_id":"FORMAL_COMPLETION:test", "side":"SELL","quantity":100,"price":1.1,
            }
            for event_id,stamp,side in (("old","2026-12-31T14:59:00+08:00","BUY"),("old-exit","2027-01-04T09:40:00+08:00","SELL"),("jan","2027-01-04T10:03:00+08:00","BUY")):
                (root/"events/trades"/(event_id+".json")).write_text(json.dumps({"event_id":event_id,"code":"159307","execution_status":"EXECUTED","side":side,"quantity":100,"price":1.1,"executed_at_beijing":stamp,"confirmed_at_beijing":stamp}))
            (root/"events/decisions").mkdir(parents=True)
            (root/"requests/live_snapshot").mkdir(parents=True)
            (root/"requests/live_snapshot/test__scheduled_review_completion.json").write_text(json.dumps({"request_id":"test","task_name":"ETF正式决策","report_type":"ETF_FORMAL_DECISION","requested_at_beijing":"2027-01-05T10:00:00+08:00","final_content":"【最终管理动作】\n159307全部退出100份。"}))
            path = root / "events/trades/jan-cont.json"
            path.write_text(json.dumps(event), encoding="utf-8")
            with patch.object(state_sync, "ROOT", root), patch.object(state_sync, "EXPERIENCE", exp):
                review = state_sync._normalize_executed_trade_case_mapping({}, "2027-01-05")
                case_updates = review["case_mapping"]["existing_case_updates"]
                self.assertEqual([(x["trade_event_id"],x["case_id"]) for x in case_updates], [("jan-cont","CASE-20270104-01")])
                state_sync.sync_experience_case_mapping_index(review)
                once = exp.read_text()
                state_sync.sync_experience_case_mapping_index(review)
                self.assertEqual(once, exp.read_text())
                row = next(l for l in once.splitlines() if "TRADE_EVENT:jan-cont " in l)
                self.assertIn("CASE-20270104-01", row)
                self.assertEqual(once.count("TRADE_EVENT:jan-cont "), 1)
                self.assertEqual(json.loads(path.read_text()), event)

    def test_late_confirmed_trial_never_reuses_unrelated_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            e = {"event_id":"late-2026", "code":"513630", "side":"BUY", "lifecycle":"Trial",
                 "execution_status":"EXECUTED", "linked_decision_id":"FORMAL_COMPLETION:explicit",
                 "executed_at_beijing":"2026-12-31T13:10:00+08:00", "confirmed_at_beijing":"2027-01-04T16:00:00+08:00"}
            (root/"events/decisions").mkdir(parents=True)
            (root/"requests/live_snapshot").mkdir(parents=True)
            (root/"requests/live_snapshot/explicit__scheduled_review_completion.json").write_text(json.dumps({"request_id":"explicit","task_name":"ETF正式决策","report_type":"ETF_FORMAL_DECISION","requested_at_beijing":"2026-12-31T13:05:00+08:00","final_content":"【最终管理动作】\n513630新建Trial 5000元，不自动下单。"}))
            body = (
                "示例 <!-- TRADE_EVENT:late-2026 -->\n"
                "<!-- AUTO_CASE_DETAILS_START -->\n"
                "### 2.3 CASE-20270104-01：其他对象\n- 成交事件：other\n"
                "<!-- AUTO_CASE_DETAILS_END -->\n## 3. 历史研究与专项回测\n"
            )
            with patch.object(state_sync, "ROOT", root):
                case, updated = state_sync._ensure_executed_trial_case_owner(e, body)
                self.assertEqual(case, "CASE-20261231-01")
                self.assertIn("### 2.4 CASE-20261231-01", updated)
                self.assertEqual(state_sync._ensure_executed_trial_case_owner(e, updated), (case, updated))
                self.assertEqual(state_sync._ensure_executed_trial_case_owner({**e, "linked_decision_id":""}, body), ("", body))
                self.assertEqual(state_sync._ensure_executed_trial_case_owner({**e, "side":"SELL"}, body), ("", body))

    def test_formal_review_reconciles_later_continuation_trade_from_prior_index_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "events" / "reviews").mkdir(parents=True)
            (root / "events" / "trades").mkdir(parents=True)
            (root / "data" / "state").mkdir(parents=True)
            (root / "ETF交易复盘与经验库_2026.md").write_text(
                "|日期时间|标的|代码|动作|数量|成交价|成交本金|实际费用|资金发生额|归属/备注|\n"
                "|2026-11-18 14:40:03|红利低波100ETF博时（159307）|159307|买入|4,600|1.076|4,949.60|待确认|-4,949.60（未含待确认费用）|CASE-20261113-04；Trial；真实成交已执行| <!-- TRADE_EVENT:old-159307 -->\n"
                "### 2.2 银证转账与非交易现金流水\n",
                encoding="utf-8",
            )
            event_id = "new-159307"
            (root / "events" / "trades" / f"{event_id}.json").write_text(json.dumps({
                "event_id": event_id,
                "execution_status": "EXECUTED",
                "confirmed_at_beijing": "2026-12-17T10:03:50+08:00",
                "executed_at_beijing": "2026-12-17T10:03:50+08:00",
                "code": "159307",
                "side": "BUY",
                "quantity": 10000,
                "price": 1.077,
                "linked_decision_id": "FORMAL_COMPLETION:formal-20261217-095728",
                "lifecycle": "Confirm",
            }), encoding="utf-8")
            with patch.object(state_sync, "ROOT", root), patch.object(
                state_sync, "EXPERIENCE", root / "ETF交易复盘与经验库_2026.md"
            ):
                review = state_sync._normalize_executed_trade_case_mapping(
                    {"case_mapping": {"existing_case_updates": [], "ineligible_executed_trades": []}},
                    "2026-12-18",
                )
            updates = review["case_mapping"]["existing_case_updates"]
            self.assertEqual(len(updates), 1)
            self.assertEqual(updates[0]["trade_event_id"], event_id)
            self.assertEqual(updates[0]["case_id"], "CASE-20261113-04")

    def test_later_continuation_reconciliation_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "events" / "reviews").mkdir(parents=True)
            (root / "events" / "trades").mkdir(parents=True)
            (root / "ETF交易复盘与经验库_2026.md").write_text(
                "|日期时间|标的|代码|动作|数量|成交价|成交本金|实际费用|资金发生额|归属/备注|\n"
                "|2026-11-18 14:40:03|红利低波100ETF博时（159307）|159307|买入|4,600|1.076|4,949.60|待确认|-4,949.60|CASE-20261113-04| <!-- TRADE_EVENT:old -->\n"
                "### 2.2 银证转账与非交易现金流水\n",
                encoding="utf-8",
            )
            event_id = "new-159307"
            (root / "events" / "trades" / f"{event_id}.json").write_text(json.dumps({
                "event_id": event_id, "execution_status": "EXECUTED",
                "confirmed_at_beijing": "2026-12-17T10:03:50+08:00",
                "code": "159307", "linked_decision_id": "FORMAL_COMPLETION:x",
            }), encoding="utf-8")
            base = {"case_mapping": {"existing_case_updates": [], "ineligible_executed_trades": []}}
            with patch.object(state_sync, "ROOT", root), patch.object(
                state_sync, "EXPERIENCE", root / "ETF交易复盘与经验库_2026.md"
            ):
                first = state_sync._normalize_executed_trade_case_mapping(base, "2026-12-18")
                second = state_sync._normalize_executed_trade_case_mapping(first, "2026-12-18")
            self.assertEqual(len(second["case_mapping"]["existing_case_updates"]), 1)
            self.assertEqual(len(second["case_mapping"]["ineligible_executed_trades"]), 0)
    def test_canonical_no_linked_decision_is_explicitly_non_case(self):
        event = {
            "event_id": "trade-no-link",
            "code": "002585",
            "execution_status": "EXECUTED",
            "linked_decision_id": None,
            "execution_attribution": {"status": "NO_LINKED_DECISION"},
        }
        self.assertEqual(
            consistency._event_level_canonical_ineligibility(event)["eligibility"],
            "EXPLICIT_CANONICAL_INELIGIBILITY",
        )

    def test_same_day_intraday_pending_case_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            current = {"market_date": "2026-09-01", "latest_valid_node": "live", "data_freshness": {"market_phase": "CONTINUOUS_AFTERNOON"}}
            event = {"event_id": "trade-1", "confirmed_at_beijing": "2026-09-01T14:40:01+08:00"}
            with patch.object(consistency, "ROOT", Path(tmp)):
                self.assertFalse(consistency._case_mapping_required(current, event))

    def test_post_close_requires_final_case_mapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            current = {"market_date": "2026-09-01", "latest_valid_node": "close", "data_freshness": {"market_phase": "POST_CLOSE_GRACE"}}
            event = {"event_id": "trade-1", "confirmed_at_beijing": "2026-09-01T14:40:01+08:00"}
            with patch.object(consistency, "ROOT", Path(tmp)):
                self.assertFalse(consistency._case_mapping_required(current, event))

    def test_old_trade_requires_final_case_mapping_on_new_day(self):
        current = {"market_date": "2026-09-02", "latest_valid_node": "live", "data_freshness": {"market_phase": "CONTINUOUS_MORNING"}}
        event = {"event_id": "trade-1", "confirmed_at_beijing": "2026-09-01T14:40:01+08:00"}
        self.assertTrue(consistency._case_mapping_required(current, event))

    def test_execution_quality_is_pending_before_same_day_full_day_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "data/state"
            state.mkdir(parents=True)
            (state / "CURRENT.json").write_text(json.dumps({
                "market_date": "2026-09-28",
                "latest_valid_node": "live",
            }), encoding="utf-8")
            trades = root / "events/trades"
            trades.mkdir(parents=True)
            (trades / "trade-1.json").write_text(json.dumps({
                "event_id": "trade-1",
                "execution_status": "EXECUTED",
                "confirmed_at_beijing": "2026-09-28T14:14:44+08:00",
            }), encoding="utf-8")
            with patch.object(consistency, "ROOT", root):
                self.assertFalse(consistency._execution_quality_projection_required())

    def test_execution_quality_is_required_after_market_date_rolls_forward(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "data/state"
            state.mkdir(parents=True)
            (state / "CURRENT.json").write_text(json.dumps({
                "market_date": "2026-09-29",
                "latest_valid_node": "live",
            }), encoding="utf-8")
            trades = root / "events/trades"
            trades.mkdir(parents=True)
            (trades / "trade-1.json").write_text(json.dumps({
                "event_id": "trade-1",
                "execution_status": "EXECUTED",
                "confirmed_at_beijing": "2026-09-28T14:14:44+08:00",
            }), encoding="utf-8")
            with patch.object(consistency, "ROOT", root):
                self.assertTrue(consistency._execution_quality_projection_required())

    def test_checker_accepts_pending_intraday_but_fails_post_close_until_mapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ETF市场行情档案_2026.md").write_text("trade-1｜archive\n", encoding="utf-8")
            experience = root / "ETF交易复盘与经验库_2026.md"
            experience.write_text("### 2.3 CASE-20260901-01：review\nTRADE_EVENT:trade-1\n", encoding="utf-8")
            trade_dir = root / "events" / "trades"
            trade_dir.mkdir(parents=True)
            (trade_dir / "trade-1.json").write_text(json.dumps({"event_id": "trade-1", "execution_status": "EXECUTED", "confirmed_at_beijing": "2026-09-01T14:40:01+08:00"}), encoding="utf-8")
            state_dir = root / "data" / "state"
            state_dir.mkdir(parents=True)
            current_path = state_dir / "CURRENT.json"
            current_path.write_text(json.dumps({"market_date": "2026-09-01", "latest_valid_node": "live", "data_freshness": {"market_phase": "CONTINUOUS_AFTERNOON"}}), encoding="utf-8")
            with patch.object(consistency, "ROOT", root):
                report = {"errors": [], "warnings": [], "checks": []}
                consistency._validate_trade_event_formal_sync(report)
                self.assertEqual(report["checks"][-1]["status"], "PASS")
                current_path.write_text(json.dumps({"market_date": "2026-09-01", "latest_valid_node": "close", "data_freshness": {"market_phase": "POST_CLOSE_GRACE"}}), encoding="utf-8")
                report = {"errors": [], "warnings": [], "checks": []}
                consistency._validate_trade_event_formal_sync(report)
                self.assertEqual(report["checks"][-1]["status"], "PASS")
                self.assertNotIn("formal_trade_sync:trade-1:formal_case_mapping_count=0", report["errors"])
                reviews = root / "events" / "reviews"
                reviews.mkdir(parents=True)
                (reviews / "2026-09-01.json").write_text(json.dumps({
                    "event_type": "FORMAL_POST_CLOSE_REVIEW",
                    "review": {"case_mapping": {"primary": {
                        "trade_event_id": "trade-1",
                        "decision_id": "decision-1",
                        "case_id": "CASE-20260901-01",
                        "security_code": "",
                    }}}
                }), encoding="utf-8")
                report = {"errors": [], "warnings": [], "checks": []}
                consistency._validate_trade_event_formal_sync(report)
                self.assertEqual(report["checks"][-1]["status"], "PASS")

    def test_historical_index_pending_row_is_allowed_intraday_but_not_post_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ETF市场行情档案_2026.md").write_text("", encoding="utf-8")
            experience = root / "ETF交易复盘与经验库_2026.md"
            experience.write_text(
                "### 2.1 2026-07-13以来完整证券成交索引\n"
                "共1笔证券交易：ETF 1笔、个股0笔\n"
                "|2026-09-01 14:40:01|测试ETF|561980|卖出|1|1|1|0|1|待复盘CASE|\n"
                "### 2.2 银证转账与非交易现金流水\n",
                encoding="utf-8",
            )
            state_dir = root / "data" / "state"
            state_dir.mkdir(parents=True)
            current_path = state_dir / "CURRENT.json"
            current_path.write_text(json.dumps({"market_date": "2026-09-01", "latest_valid_node": "live", "data_freshness": {"market_phase": "CONTINUOUS_AFTERNOON"}}), encoding="utf-8")
            with patch.object(consistency, "ROOT", root):
                report = {"errors": [], "warnings": [], "checks": []}
                consistency._validate_historical_trade_case_mapping(report)
                self.assertEqual(report["checks"][-1]["status"], "PASS")
                current_path.write_text(json.dumps({"market_date": "2026-09-01", "latest_valid_node": "close", "data_freshness": {"market_phase": "POST_CLOSE_GRACE"}}), encoding="utf-8")
                report = {"errors": [], "warnings": [], "checks": []}
                consistency._validate_historical_trade_case_mapping(report)
                self.assertEqual(report["checks"][-1]["status"], "PASS")

    def test_repeated_build_preserves_existing_when_only_generated_at_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "data" / "state"
            state.mkdir(parents=True)
            (state / "account_fact.json").write_text("{}", encoding="utf-8")
            with patch.object(reconciliation, "ROOT", root), patch.object(reconciliation, "STATE", state), patch.object(reconciliation, "OUT", state / "execution_reconciliation.json"), patch.object(reconciliation, "now_text", side_effect=["2026-09-07T22:00:00+08:00", "2026-09-07T22:01:00+08:00"]):
                first = reconciliation.build()
                second = reconciliation.build()
            stored = json.loads((state / "execution_reconciliation.json").read_text(encoding="utf-8"))
            self.assertEqual(first, second)
            self.assertEqual(stored["generated_at"], "2026-09-07T22:00:00+08:00")

    def test_material_reconciliation_change_refreshes_generation_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            decision_dir = root / "events" / "decisions"
            trade_dir = root / "events" / "trades"
            state = root / "data" / "state"
            decision_dir.mkdir(parents=True)
            trade_dir.mkdir(parents=True)
            state.mkdir(parents=True)
            (state / "account_fact.json").write_text("{}", encoding="utf-8")
            with patch.object(reconciliation, "ROOT", root), patch.object(reconciliation, "STATE", state), patch.object(reconciliation, "OUT", state / "execution_reconciliation.json"), patch.object(reconciliation, "now_text", return_value="2026-09-07T22:00:00+08:00"):
                reconciliation.build()
            decision_id = "20260907_220500_trade_159326"
            decision_time = datetime.now(reconciliation.TZ) - timedelta(minutes=10)
            (decision_dir / f"{decision_id}.json").write_text(json.dumps({"event_type": "FORMAL_DECISION", "decision_id": decision_id, "market_date": decision_time.date().isoformat(), "decision_time_beijing": decision_time.isoformat(timespec="seconds"), "candidate_code": "159326", "candidate_name": "电网设备ETF", "formal_decision": {"lifecycle": "Trial已执行", "amount_action": "买入3000份，成交金额4953元"}}), encoding="utf-8")
            (trade_dir / f"{decision_id}.json").write_text(json.dumps({"event_id": decision_id, "code": "159326", "side": "BUY", "quantity": 3000, "amount": 4953.0, "executed_at_beijing": decision_time.isoformat(timespec="seconds"), "linked_decision_id": decision_id, "execution_status": "EXECUTED"}), encoding="utf-8")
            with patch.object(reconciliation, "ROOT", root), patch.object(reconciliation, "STATE", state), patch.object(reconciliation, "OUT", state / "execution_reconciliation.json"), patch.object(reconciliation, "now_text", return_value="2026-09-07T22:01:00+08:00"):
                result = reconciliation.build()
            stored = json.loads((state / "execution_reconciliation.json").read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "RECONCILED")
            self.assertEqual(stored["generated_at"], "2026-09-07T22:01:00+08:00")
            self.assertEqual(stored["matches"][0]["status"], "CONFIRMED_BY_TRADE_EVENT")

    def test_planned_amount_prefers_explicit_principal_over_price(self):
        self.assertEqual(reconciliation.parse_money("以1.651元买入3000份，成交本金4953元"), 4953)

    def test_exact_linked_trade_before_formal_decision_is_reconciled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            decision_dir = root / "events" / "decisions"
            trade_dir = root / "events" / "trades"
            decision_dir.mkdir(parents=True)
            trade_dir.mkdir(parents=True)
            decision_id = "20260902_141753_trade_159326"
            decision_time = datetime.now(reconciliation.TZ) - timedelta(minutes=10)
            trade_time = decision_time - timedelta(minutes=4)
            market_date = decision_time.date().isoformat()
            (decision_dir / f"{decision_id}.json").write_text(json.dumps({"event_type": "FORMAL_DECISION", "decision_id": decision_id, "market_date": market_date, "decision_time_beijing": decision_time.isoformat(timespec="seconds"), "candidate_code": "159326", "candidate_name": "电网设备ETF", "formal_decision": {"lifecycle": "Trial已执行", "amount_action": "买入3000份，成交价1.651元，成交金额4953元"}}), encoding="utf-8")
            event_id = "20260902_141753_trade_159326"
            (trade_dir / f"{event_id}.json").write_text(json.dumps({"event_id": event_id, "code": "159326", "side": "BUY", "quantity": 3000, "price": 1.651, "amount": 4953.0, "executed_at_beijing": trade_time.isoformat(timespec="seconds"), "linked_decision_id": decision_id, "execution_status": "EXECUTED"}), encoding="utf-8")
            with patch.object(reconciliation, "ROOT", root):
                result = reconciliation.build()
            self.assertEqual(result["status"], "RECONCILED")
            self.assertEqual(result["actionable_count"], 0)
            match = next(item for item in result["matches"] if event_id in item["trade_event_ids"])
            self.assertEqual(match["status"], "CONFIRMED_BY_TRADE_EVENT")

    def test_candidate_does_not_create_buy_for_explicit_sell_decision(self):
        event = {"event_type": "FORMAL_DECISION", "decision_id": "sell-decision", "market_date": "2026-09-03", "decision_time_beijing": "2026-09-03T09:42:59+08:00", "candidate_code": "518880", "candidate_name": "黄金ETF", "formal_decision": {"lifecycle": "Trial观察候选", "amount_action": "通信ETF（515880）已卖出全部7,400份，成交金额4,795.20元；新增买入0元。"}}
        intents = reconciliation.decision_intents(event)
        self.assertEqual([(x["code"], x["side"]) for x in intents], [("515880", "SELL")])

    def test_explicit_buy_object_creates_buy_intent(self):
        event = {"event_type": "FORMAL_DECISION", "decision_id": "buy-decision", "market_date": "2026-09-03", "decision_time_beijing": "2026-09-03T11:17:54+08:00", "candidate_code": "518880", "candidate_name": "黄金ETF", "formal_decision": {"lifecycle": "黄金ETF进入Trial", "amount_action": "黄金ETF（518880）于11:21:04以9.109元买入500份，成交本金4,554.50元。"}}
        intents = reconciliation.decision_intents(event)
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0]["code"], "518880")
        self.assertEqual(intents[0]["side"], "BUY")
        self.assertEqual(intents[0]["planned_amount_yuan"], 4554)

    def test_issue_268_legacy_case_row_passes_at_post_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ETF市场行情档案_2026.md").write_text("", encoding="utf-8")
            (root / "ETF交易复盘与经验库_2026.md").write_text("### 2.1 2026-07-13以来完整证券成交索引\n共1笔证券交易：ETF 1笔、个股0笔\n|2026-07-13 09:36:14|测试ETF|159941|买入|1|1|1|0|1|CASE-20260713-01|\n### 2.2 银证转账与非交易现金流水\n### 2.3 CASE-20260713-01：legacy\n", encoding="utf-8")
            state = root / "data/state"
            state.mkdir(parents=True)
            (state / "CURRENT.json").write_text(json.dumps({"market_date": "2026-08-26", "latest_valid_node": "close", "data_freshness": {"market_phase": "POST_CLOSE_GRACE"}}), encoding="utf-8")
            with patch.object(consistency, "ROOT", root):
                report = {"errors": [], "warnings": [], "checks": []}
                consistency._validate_historical_trade_case_mapping(report)
            self.assertEqual(report["checks"][-1]["status"], "PASS")

    def test_formal_trade_event_requires_case_after_review_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ETF市场行情档案_2026.md").write_text("trade-1｜archive\n", encoding="utf-8")
            (root / "ETF交易复盘与经验库_2026.md").write_text("TRADE_EVENT:trade-1\n", encoding="utf-8")
            trade_dir = root / "events/trades"
            trade_dir.mkdir(parents=True)
            (trade_dir / "trade-1.json").write_text(json.dumps({"event_id": "trade-1", "execution_status": "EXECUTED", "confirmed_at_beijing": "2026-09-01T14:40:01+08:00"}), encoding="utf-8")
            reviews = root / "events/reviews"
            reviews.mkdir(parents=True)
            (reviews / "2026-09-01.json").write_text(json.dumps({"event_type": "FORMAL_POST_CLOSE_REVIEW", "review": {"review_scope": "FULL_DAY", "review_version": "V2.2.32_FULL_DAY", "case_mode": "FULL_DAY_REVIEW", "review_boundary": "交易日收盘后全天复盘"}}), encoding="utf-8")
            state = root / "data/state"
            state.mkdir(parents=True)
            (state / "CURRENT.json").write_text(json.dumps({"market_date": "2026-09-01", "latest_valid_node": "close", "data_freshness": {"market_phase": "POST_CLOSE_GRACE"}}), encoding="utf-8")
            with patch.object(consistency, "ROOT", root):
                report = {"errors": [], "warnings": [], "checks": []}
                consistency._validate_trade_event_formal_sync(report)
            self.assertEqual(report["checks"][-1]["status"], "FAIL")
            self.assertIn("formal_trade_sync:trade-1:formal_case_mapping_count=0", report["errors"])


    def test_multi_case_allocation_requires_explicit_quantities_and_conserves_trade_quantity(self):
        event_id = "trade-multi-case"
        event = {"event_id": event_id, "code": "603618", "quantity": 1400, "linked_decision_id": "FORMAL_COMPLETION:formal-20261216-143332"}
        line = "|2026-12-16 14:38:20|杭电股份（603618）|603618|卖出|1,400|21.760|30,464.00|待确认|30,464.00|CASE-20261126-01（900股）；CASE-20261210-02（500股） <!-- TRADE_EVENT:trade-multi-case --><!-- CASE_ALLOCATIONS:CASE-20261126-01=900,CASE-20261210-02=500 -->|"
        allocations = consistency._transaction_index_allocations(line)
        self.assertEqual(allocations, [
            {"case_id": "CASE-20261126-01", "quantity": 900},
            {"case_id": "CASE-20261210-02", "quantity": 500},
        ])
        mappings = {event_id: [
            {"trade_event_id": event_id, "decision_id": event["linked_decision_id"], "case_id": item["case_id"], "security_code": "603618", "allocation_quantity": item["quantity"]}
            for item in allocations
        ]}
        self.assertIsNone(consistency._validate_canonical_case_mapping(event, mappings))
        bad = dict(mappings)
        bad[event_id] = [dict(item) for item in mappings[event_id]]
        bad[event_id][1]["allocation_quantity"] = 499
        self.assertIn("allocation_total", consistency._validate_canonical_case_mapping(event, bad))
        bad[event_id][1].pop("allocation_quantity")
        self.assertIn("requires_explicit_quantities", consistency._validate_canonical_case_mapping(event, bad))

    def test_multi_case_transaction_index_passes_both_formal_and_historical_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            event_id = "trade-multi-case"
            trade_dir = root / "events" / "trades"
            trade_dir.mkdir(parents=True)
            event = {
                "event_id": event_id,
                "code": "603618",
                "name": "杭电股份",
                "side": "SELL",
                "quantity": 1400,
                "price": 21.76,
                "execution_status": "EXECUTED",
                "confirmed_at_beijing": "2026-12-16T14:38:20+08:00",
                "linked_decision_id": "FORMAL_COMPLETION:formal-20261216-143332",
            }
            (trade_dir / f"{event_id}.json").write_text(json.dumps(event), encoding="utf-8")
            (root / "ETF市场行情档案_2026.md").write_text(f"{event_id}｜archive\n", encoding="utf-8")
            index_row = (
                "|2026-12-16 14:38:20|杭电股份（603618）|603618|卖出|1,400|21.760|30,464.00|待确认|30,464.00|"
                "CASE-20261126-01（分摊900股）；CASE-20261210-02（分摊500股） "
                f"<!-- TRADE_EVENT:{event_id} --><!-- CASE_ALLOCATIONS:CASE-20261126-01=900,CASE-20261210-02=500 -->|"
            )
            experience = root / "ETF交易复盘与经验库_2026.md"
            experience.write_text(
                "### 2.1 2026-07-13以来完整证券成交索引\n"
                "共1笔证券交易：ETF 0笔、个股1笔\n"
                + index_row + "\n"
                + "### 2.2 银证转账与非交易现金流水\n"
                + "### 2.3 CASE-20261126-01：first\n"
                + "### 2.4 CASE-20261210-02：second\n",
                encoding="utf-8",
            )
            state = root / "data" / "state"
            state.mkdir(parents=True)
            (state / "CURRENT.json").write_text(json.dumps({
                "market_date": "2026-12-17",
                "latest_valid_node": "1130",
                "data_freshness": {"market_phase": "CONTINUOUS_MORNING"},
            }), encoding="utf-8")
            with patch.object(consistency, "ROOT", root):
                report = {"errors": [], "warnings": [], "checks": []}
                consistency._validate_trade_event_formal_sync(report)
                self.assertEqual(report["checks"][-1]["status"], "PASS", report["checks"][-1]["detail"])
                report = {"errors": [], "warnings": [], "checks": []}
                consistency._validate_historical_trade_case_mapping(report)
                self.assertEqual(report["checks"][-1]["status"], "PASS", report["checks"][-1]["detail"])

    def test_multi_case_index_parser_rejects_missing_duplicate_or_nonpositive_allocations(self):
        self.assertEqual(consistency._transaction_index_allocations("CASE-20261126-01; CASE-20261210-02"), [])
        self.assertEqual(consistency._transaction_index_allocations("<!-- CASE_ALLOCATIONS:CASE-20261126-01=900,CASE-20261126-01=500 -->"), [])
        self.assertEqual(consistency._transaction_index_allocations("<!-- CASE_ALLOCATIONS:CASE-20261126-01=0 -->"), [])


if __name__ == "__main__":
    unittest.main()
