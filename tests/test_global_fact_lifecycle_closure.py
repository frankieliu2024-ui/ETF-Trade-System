from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts.lifecycle_state import _completion_trial_decisions, _resolution
from scripts.formal_opportunity_projection import build_formal_fact_display, validate_formal_fact_display
from scripts.process_state_sync_request import normalize_broker_account_fact_ingress, merge_account_fact


class GlobalFactLifecycleClosureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def completion(self, identity, text, stamp):
        dest = self.root / "requests/live_snapshot" / f"{identity}__scheduled_review_completion.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps({"request_id": identity, "report_type": "ETF_FORMAL_DECISION",
                                    "task_name": "ETF正式决策", "requested_at_beijing": stamp,
                                    "final_content": text}, ensure_ascii=False))

    def test_explicit_trade_identity_wins_over_other_report_and_confirmation_time(self):
        self.completion("correct", "159930：新建Trial，5,000元。", "2026-12-28T13:32:19+08:00")
        self.completion("later", "159930 继续持有；513630 建议Trial金额。", "2026-12-28T14:27:28+08:00")
        event = {"event_id": "buy", "side": "BUY", "code": "159930", "lifecycle": "Trial",
                 "linked_decision_id": "FORMAL_COMPLETION:correct",
                 "executed_at_beijing": "2026-12-28T13:38:55+08:00",
                 "confirmed_at_beijing": "2026-12-28T17:00:00+08:00"}
        items = _completion_trial_decisions(self.root, [event])
        self.assertEqual([x["decision_id"] for x in items], ["FORMAL_COMPLETION:correct"])
        self.assertEqual(_completion_trial_decisions(self.root, [dict(event, linked_decision_id="other")]), [])

    def test_terminal_resolution_cannot_be_overridden_by_conditional_holding_review(self):
        from datetime import date
        self.completion("terminal", "159565、159699、560280均形成失败并转入持仓管理；失败不自动卖出。", "2026-12-28T14:27:28+08:00")
        self.completion("later", "159565：若继续劣化则全部退出；继续持有。", "2026-12-30T14:25:47+08:00")
        trial = {"candidate_code": "159565", "decision_id": "opening", "mandatory_decision_market_date": "2026-12-25",
                 "decision_time_beijing": "2026-12-22T10:00:00+08:00"}
        resolved = _resolution(self.root, trial, date(2026,12,30), [])
        self.assertEqual(resolved["status"], "HOLDING_MANAGEMENT")
        self.assertEqual(resolved["decision_id"], "FORMAL_COMPLETION:terminal")
        self.assertEqual(resolved["decision_time_beijing"], "2026-12-28T14:27:28+08:00")
        trial["candidate_code"] = "513630"
        self.completion("mixed", "513630继续但不追加，159565判定Trial失败并转入持仓管理。", "2026-12-30T14:27:28+08:00")
        self.assertIsNone(_resolution(self.root, trial, date(2026,12,30), []))

    def test_full_snapshot_replaces_alias_and_cash_provenance_without_touching_history(self):
        prior = {"cash": 78767.46, "floating_pnl": -264.09, "day_pnl":135.30, "day_pnl_pct":0.08,
                 "last_confirmed_market_date":"2026-12-28","cash_fact_status":"DERIVED_GROSS_PENDING_FEES",
                 "cash_derived_before_unconfirmed_fees":78767.46,"trades":[{"event_id":"existing"}]}
        request = {"request_id":"close","source":"CHATGPT_USER_BROKER_SCREENSHOT",
                   "request_type":"ACCOUNT_FACT_REFRESH","submitted_at_beijing":"2026-12-30T15:53:00+08:00"}
        supplied = {"source_snapshot_time_beijing":"2026-12-30T15:53:00+08:00", "total_asset":163893.66,
                    "stock_market_value":85126.4,"cash":78766.26,"positions":[],"positions_completeness":"COMPLETE"}
        # Real close shape: include accounted market value in the position rows.
        supplied["positions"] = [{"code":"159565","name":"ETF","quantity":100,"market_value":85126.4,"asset_type":"ETF"}]
        normalized, _ = normalize_broker_account_fact_ingress(request,supplied)
        merged = merge_account_fact(prior,normalized)
        self.assertEqual(merged["cash"],78766.26)
        self.assertEqual(merged["last_confirmed_market_date"],"2026-12-30")
        self.assertEqual(merged["screenshot_display_time"],"2026-12-30T15:53:00+08:00")
        self.assertEqual(merged["cash_fact_status"],"BROKER_CONFIRMED")
        self.assertNotIn("cash_derived_before_unconfirmed_fees",merged)
        for key in ("holding_pnl","floating_pnl","daily_pnl","day_pnl","daily_pnl_pct","day_pnl_pct"):
            self.assertIsNone(merged[key])
        self.assertEqual(merged["trades"],prior["trades"])

    def test_fact_display_preserves_cash_and_unknown_risk(self):
        facts = {"account_funding":{"cash":78767.46,"deployable_cash":77767.46,"reserved_cash_for_settlement":1000},
                 "managed_position_sell_review":{"positions":[{"code":"159565","management_scope":"HELD_ETF"}]},
                 "holding_risk_reviews":[{"code":"159565","current_return_pct":None,"highest_return_pct":2.98628,
                                          "drawdown_pct":None,"fixed_ratio_triggered":None}]}
        display = build_formal_fact_display(facts)
        self.assertIn("可部署现金：77,767.46元",display["funding_line"])
        self.assertIn("最高收益率+2.99%",display["holding_risk_lines"]["159565"])
        self.assertIn("固定比例尚未确认",display["holding_risk_lines"]["159565"])
        content = display["funding_line"] + "\n" + display["holding_risk_lines"]["159565"]
        validate_formal_fact_display(display,content)
        with self.assertRaises(ValueError):
            validate_formal_fact_display(display,content.replace("77,767.46","78,767.46"))
        with self.assertRaises(ValueError):
            validate_formal_fact_display(display,display["funding_line"])

    def test_formal_display_distinguishes_observations_and_due_trials(self):
        facts = {
            "account_funding": {"cash": 78766.26, "reserved_cash_for_settlement": 1000, "deployable_cash": 77766.26},
            "analysis_coverage": {"observed_etfs_total": 2, "observed_etf_objects": [
                {"code": "588000", "name": "科创50ETF"}, {"code": "159781", "name": "创业板ETF"}]},
            "formal_etf_discovery": {"discovery": {"candidates": [{"code": "159259"}]}},
            "lifecycle_projection": {"active_lifecycles": [
                {"security_code": "159930", "lifecycle_status": "ACTIVE_TRIAL",
                 "mandatory_decision_market_date": "2026-12-31"},
                {"security_code": "511270", "lifecycle_status": "ACTIVE_TRIAL",
                 "mandatory_decision_market_date": "2027-01-05"}]},
        }
        display = build_formal_fact_display(facts)
        base = display["funding_line"] + "\n【全市场发现】159259\n【观察ETF】588000、159781\n"
        with self.assertRaisesRegex(ValueError, "observation objects missing"):
            validate_formal_fact_display(display, base.replace("、159781", ""), decision_market_date="2026-12-31")
        with self.assertRaisesRegex(ValueError, "due Trial"):
            validate_formal_fact_display(display, base + "159930继续但不追加，若转弱则失败并转入持仓管理。",
                                         decision_market_date="2026-12-31")
        validate_formal_fact_display(display, base + "159930判定失败并转入持仓管理。",
                                     decision_market_date="2026-12-31")
        validate_formal_fact_display(display, base + "159930关键证据缺失，延期一次至2027-01-04，默认失败。",
                                     decision_market_date="2026-12-31")
        # A theme-level Discovery summary need not list every candidate.
        validate_formal_fact_display(display, base.replace("159259", "科技组") + "159930判定失败并转入持仓管理。",
                                     decision_market_date="2026-12-31")
