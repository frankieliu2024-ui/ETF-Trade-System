
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from sync_formal_files import normalize_dashboard_projection, latest_canonical_formal_decision, format_position_pnl, build_dashboard_block, render_decision_projection, render_same_day_formal_decision_index, canonical_security_display, _formal_decision_index_records
from process_state_sync_request import latest_formal_review_decision


class DashboardProjectionTests(unittest.TestCase):
    def test_premarket_run_index_uses_decision_day_not_prior_fact_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "requests/live_snapshot").mkdir(parents=True)
            (root / "data/state").mkdir(parents=True)
            (root / "data/state/CURRENT.json").write_text(json.dumps({"market_date": "2026-12-29"}))
            completion = root / "requests/live_snapshot/etf-formal-20261230-085754__scheduled_review_completion.json"
            body = ("【ETF正式决策】2026-12-29 08:57 正式判断\n【判断时点与事实边界】\n"
                    "判断截止时间为2026-12-30 08:57（北京时间）。\n"
                    "【最终管理动作】\n建议新增部署0元、建议释放0元。")
            completion.write_text(json.dumps({"task_name": "ETF正式决策", "report_type": "ETF_FORMAL_DECISION",
                "market_date": "2026-12-29", "final_content": body}, ensure_ascii=False))
            result = render_same_day_formal_decision_index(root, {})
            self.assertIn("正式决策日期：2026-12-30；市场日期：2026-12-29", result)
            self.assertIn("08:57", result)
            self.assertIn("建议新增部署0元、建议释放0元", result)
            self.assertIn("08:57 正式判断", result)
            self.assertEqual(json.loads(completion.read_text())["final_content"], body)

    def test_same_day_projection_keeps_all_formal_completion_nodes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "requests/live_snapshot").mkdir(parents=True)
            (root / "data/state").mkdir(parents=True)
            (root / "data/state/CURRENT.json").write_text(json.dumps({"market_date": "2026-12-30"}), encoding="utf-8")
            for stamp, code in (("100319", "511270"), ("105750", "563900")):
                content = f"【ETF正式决策】2026-12-30 {stamp[:2]}:{stamp[2:4]} 正式判断\\n\\n【最终管理动作】\\n1. 标的（{code}）：新建Trial，金额5,000元。"
                path = root / "requests/live_snapshot" / f"etf-formal-20261230-{stamp}__scheduled_review_completion.json"
                path.write_text(json.dumps({"task_name": "ETF正式决策", "report_type": "ETF_FORMAL_DECISION", "market_date": "2026-12-30", "final_content": content}, ensure_ascii=False), encoding="utf-8")
            records = _formal_decision_index_records(root, "2026-12-30")
            self.assertEqual([item["stamp"].strftime("%H:%M") for item in records], ["10:03", "10:57"])
            rendered = render_same_day_formal_decision_index(root, {})
            self.assertIn("|10:03|", rendered)
            self.assertIn("|10:57|", rendered)

    def test_run_readback_independent_of_actions_and_legacy_fact_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            completions = root / "requests/live_snapshot"
            completions.mkdir(parents=True)
            (root / "data/state").mkdir(parents=True)
            (root / "data/state/CURRENT.json").write_text(json.dumps({"market_date": "2026-12-30"}))
            body = {}
            for stamp, heading_day, management in (
                ("085754", "2026-12-29", "1. 10年地方债ETF海富通（511270）：新建Trial，5,000元。"),
                ("100319", "2026-12-30", "1. 511270继续Trial但不追加。\n2. 建议新增部署0元、建议释放0元。"),
                ("105750", "2026-12-30", "1. 继续持有，不追加；建议新增部署0元；建议释放0元。"),
                ("132825", "2026-12-30", "1. 建议新增部署0元、建议释放0元。"),
                ("142953", "2026-12-30", "无法识别的动作。"),
            ):
                minute = stamp[:2] + ":" + stamp[2:4]
                content = (f"【ETF正式决策】{heading_day} {minute} 正式判断\n"
                           f"【判断时点与事实边界】\n判断截止时间为2026-12-30 {minute}（北京时间）。\n"
                           f"【最终管理动作】\n{management}")
                path = completions / f"etf-formal-20261230-{stamp}__scheduled_review_completion.json"
                path.write_text(json.dumps({"task_name": "ETF正式决策", "report_type": "ETF_FORMAL_DECISION",
                                            "market_date": heading_day, "final_content": content}, ensure_ascii=False))
                body[path] = path.read_bytes()
            rendered = render_same_day_formal_decision_index(root, {})
            self.assertIn("08:57 正式判断", rendered)
            self.assertIn("正文标题时点2026-12-29 08:57不一致", rendered)
            self.assertIn("|08:57|新建 Trial|", rendered)
            for minute in ("10:03", "10:57", "13:28"):
                self.assertIn(f"{minute} 正式判断", rendered)
                self.assertNotIn(f"|{minute}|", rendered)
            self.assertIn("14:29 正式判断", rendered)
            self.assertIn("无法识别的动作", rendered)
            self.assertEqual(rendered.count("|08:57|"), 1)
            for path, expected in body.items():
                self.assertEqual(path.read_bytes(), expected)
            # Keep the original previous-close fact date as stored, but use
            # the run clock for the decision identity.
            for path in list(body)[1:]:
                path.unlink()
            latest = latest_canonical_formal_decision(root)
            self.assertEqual(latest["_decision_stamp"], "2026-12-30T08:57:54+08:00")
            self.assertEqual(latest["_event_market_date"], "2026-12-29")

    def test_zero_counts_and_negations_are_not_core_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            completions = root / "requests/live_snapshot"
            completions.mkdir(parents=True)
            body = ("【ETF正式决策】2026-12-31 10:02 正式判断\n"
                    "【最终管理动作】\n"
                    "1. 能源ETF汇添富（159930）继续Trial但仅延期一次，最迟13:00决议。\n"
                    "2. 24个Discovery对象均受限候选；机会ETF0个、建议Trial0个、Confirm升级0个。\n"
                    "3. 建议部署0元、建议释放0元、实际成交0笔。")
            path = completions / "etf-formal-20261231-100239__scheduled_review_completion.json"
            path.write_text(json.dumps({"task_name": "ETF正式决策", "report_type": "ETF_FORMAL_DECISION",
                                        "final_content": body}, ensure_ascii=False))
            rendered = render_same_day_formal_decision_index(root, {"updated_at": "2026-12-31T10:10:00+08:00"})
            self.assertIn("10:02 正式判断", rendered)
            self.assertIn("159930", rendered)
            self.assertIn("最迟13:00决议", rendered)
            self.assertIn("建议部署0元、建议释放0元", rendered)
            self.assertNotIn("|10:02|", rendered)
            self.assertEqual(json.loads(path.read_text())["final_content"], body)

    def test_invalid_completion_archive_not_no_action_or_no_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "requests/live_snapshot").mkdir(parents=True)
            path = root / "requests/live_snapshot/etf-formal-20261230-100319__scheduled_review_completion.json"
            path.write_text("{broken")
            output = render_same_day_formal_decision_index(root, {"updated_at": "2026-12-30T11:00:00+08:00"})
            self.assertIn("- 10:03：发现正式决策完成记录路径，内容无法回读（归档异常）；实际运行未确认。", output)
            self.assertNotIn("明确无核心动作", output)
            self.assertEqual(path.read_text(), "{broken")

    def test_event_projection_and_completion_alias_deduplicate_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "requests/live_snapshot").mkdir(parents=True)
            (root / "events/reviews").mkdir(parents=True)
            completion_rel = "requests/live_snapshot/etf-formal-20261230-100319__scheduled_review_completion.json"
            content = "【ETF正式决策】2026-12-30 10:03 正式判断\n【最终管理动作】\n建议新增部署0元、建议释放0元。"
            (root / completion_rel).write_text(json.dumps({"report_type": "ETF_FORMAL_DECISION", "task_id": "opaque-platform-id",
                                                           "task_name": "ETF正式决策", "final_content": content}))
            (root / "events/reviews/formal_run.json").write_text(json.dumps({"event_type": "FORMAL_DECISION_REPORT",
                "source_completion_path": completion_rel, "decision_time_beijing": "2026-12-30T10:03:19+08:00",
                "presentation_binding": {"full_content": content}}))
            output = render_same_day_formal_decision_index(root, {"updated_at": "2026-12-30T13:34:49+08:00"})
            self.assertEqual(output.count("10:03 正式判断"), 1)
            self.assertIn("正式事件已归档", output)
            self.assertIn("[事件](events/reviews/formal_run.json)", output)
            self.assertIn("建议新增部署0元、建议释放0元", output)
            event_path = root / "events/reviews/formal_run.json"
            event = json.loads(event_path.read_text())
            event["presentation_binding"]["full_content"] = "不一致的事件正文"
            event_path.write_text(json.dumps(event, ensure_ascii=False))
            mismatched = render_same_day_formal_decision_index(root, {"updated_at": "2026-12-30T13:34:49+08:00"})
            self.assertIn("事件与冻结正文不一致", mismatched)
            self.assertNotIn("正式事件已归档", mismatched)
            self.assertEqual(mismatched.count("10:03 正式判断"), 1)

    def test_confirm_upgrade_parser_ignores_negated_phrase_and_accepts_explicit_amount(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data/state").mkdir(parents=True)
            (root / "requests/live_snapshot").mkdir(parents=True)
            (root / "data/state/CURRENT.json").write_text(json.dumps({"market_date": "2026-12-24"}), encoding="utf-8")
            def write_completion(name, content):
                (root / "requests/live_snapshot" / name).write_text(json.dumps({
                    "task_name": "ETF正式决策", "requested_at_beijing": "2026-12-24T10:57:00+08:00",
                    "final_content": content,
                }, ensure_ascii=False), encoding="utf-8")
            write_completion("negative__scheduled_review_completion.json", "【最终管理动作】\n1. 港股低波红利ETF摩根（513630）：不升级Confirm，继续但不追加。")
            self.assertEqual(_formal_decision_index_records(root, "2026-12-24")[0]["action_status"], "未结构化动作")
            negative = render_same_day_formal_decision_index(root, {})
            self.assertIn("不升级Confirm，继续但不追加", negative)
            self.assertNotIn("|升级 Confirm|", negative)
            (root / "requests/live_snapshot" / "negative__scheduled_review_completion.json").unlink()
            write_completion("positive__scheduled_review_completion.json", "【最终管理动作】\n1. 港股低波红利ETF摩根（513630）：升级Confirm，金额10,000元。")
            self.assertIn("升级Confirm建议", _formal_decision_index_records(root, "2026-12-24")[0]["action_status"])
            (root / "data/state/CURRENT.json").write_text(
                json.dumps({"market_date": "2026-12-24", "generated_at_beijing": "2026-12-25T01:00:00+08:00"}),
                encoding="utf-8",
            )
            positive = render_same_day_formal_decision_index(root, {})
            self.assertEqual(positive.count("|升级 Confirm|"), 1)
            self.assertIn("市场日期：2026-12-24", positive)

    def test_unread_decision_does_not_look_like_confirmed_no_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = render_same_day_formal_decision_index(Path(tmp), {"updated_at": "2027-01-04T15:00:00+08:00"})
            self.assertIn("未回读到该市场日", output)
            self.assertNotIn("已回读正式决策", output)

    def test_quote_and_high_water_coverage_use_independent_clocks(self):
        from sync_formal_files import _dashboard_fact_time, fixed_ratio_metrics
        pos = {"quantity":100,"cost":1.0,"current_price":1.06,"_market_snapshot_as_of":"2026-12-25T07:00:00Z",
               "fixed_ratio_quote":{"eligible":True,"effective_as_of":"2026-12-25T15:00:00+08:00"}}
        covered = {"coverage_as_of":"2026-12-25T14:55:00+08:00","high_water_return_pct":8.0}
        self.assertEqual(_dashboard_fact_time(pos["_market_snapshot_as_of"], "无行情报价"), "2026-12-25 15:00")
        self.assertEqual(fixed_ratio_metrics(pos, covered), ("+6.00%","+8.00%","2.00%","2026-12-25 14:55"))
        self.assertEqual(fixed_ratio_metrics(pos, {"high_water_return_pct":8.0})[-1],"未覆盖")
        self.assertEqual(_dashboard_fact_time("", "无行情报价"),"无行情报价")

    def test_moved_lifecycle_block_does_not_erase_following_state_sections(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            text = ("<!-- AUTO_STATE_SYNC_START -->\n### 当日正式决策索引\ndecision\n"
                    "### 当前有效生命周期\nlegacy\n### 账户资金与风险\naccounts\n"
                    "### 当前持仓事实\nholdings\n### 观察ETF\nwatch\n"
                    "<!-- AUTO_STATE_SYNC_END -->\n")
            result = normalize_dashboard_projection(text, root, {})
            self.assertNotIn("legacy", result)
            for token in ("decision", "accounts", "holdings", "watch"):
                self.assertIn(token, result)
            self.assertEqual(result, normalize_dashboard_projection(result, root, {}))
            self.assertLess(result.index("### 当前有效生命周期"), result.index("### 当前持仓事实"))

    def test_normalize_hides_historical_corrections_but_keeps_registered_anchors_and_derives_next_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calendar = root / "config/market"
            calendar.mkdir(parents=True)
            (calendar / "a_share_trading_calendar_2026.json").write_text(
                json.dumps({"closed_dates": ["2026-09-03"]}), encoding="utf-8"
            )
            text = (
                "top\n### 下一关键节点\nold\n"
                "<!-- AUTO_TRADE_FACT_CORRECTIONS_START -->\n"
                "FEE_old｜历史费用\n"
                "<!-- AUTO_TRADE_FACT_CORRECTIONS_END -->\n"
            )
            result = normalize_dashboard_projection(
                text, root, {"updated_at": "2026-09-02T21:05:00+08:00"}
            )
            self.assertIn(
                "<!-- AUTO_TRADE_FACT_CORRECTIONS_START -->\n<!-- AUTO_TRADE_FACT_CORRECTIONS_END -->",
                result,
            )
            self.assertNotIn("FEE_old", result)
            self.assertIn("下一可交易节点：A股下一交易日 2026-09-04", result)
            self.assertIn("不生成订单", result)

    def test_latest_formal_review_wins_over_narrow_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            review_dir = root / "events/reviews"
            review_dir.mkdir(parents=True)
            (review_dir / "2026-09-02.json").write_text(
                json.dumps({
                    "updated_at_beijing": "2026-09-02T23:18:34+08:00",
                    "review": {
                        "reviewed_at_beijing": "2026-09-02T22:00:00+08:00",
                        "risk_permission": "允许Trial",
                        "main_candidate": "电网设备ETF（159326）",
                        "action": "盘后不新增交易。",
                        "lifecycle": {"159326": "Trial继续成立", "515880": "Trial已关闭"},
                        "data_time": {"a_share_effective_close_beijing": "2026-09-02T15:00:00+08:00"},
                    },
                }, ensure_ascii=False), encoding="utf-8"
            )
            result = latest_formal_review_decision(root)
            self.assertEqual(result["risk_permission"], "允许Trial")
            self.assertEqual(result["main_candidate"], "电网设备ETF（159326）")
            self.assertIn("515880", result["lifecycle"])

    def test_completed_report_presentation_populates_dashboard_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "events" / "reviews").mkdir(parents=True)
            (root / "data" / "state").mkdir(parents=True)
            (root / "events" / "reviews" / "formal_test.json").write_text(json.dumps({
                "event_type": "FORMAL_DECISION_REPORT",
                "reviewed_at_beijing": "2026-10-27T14:55:57+08:00",
                "presentation_binding": {
                    "full_content": "风险许可为保留现金、管理既有仓位、暂不新增。候选中仅将银行ETF富国（159887）评为机会ETF。建议新增部署0元，实际释放0份。"
                }
            }, ensure_ascii=False), encoding="utf-8")
            (root / "data" / "state" / "account_fact.json").write_text(json.dumps({
                "updated_at": "2026-10-27T15:36:44+08:00",
                "positions": []
            }), encoding="utf-8")
            decision = latest_canonical_formal_decision(root)
            self.assertEqual(decision["risk_permission"], "保留现金、管理既有仓位、暂不新增")
            self.assertIn("银行ETF富国", decision["main_candidate"])
            self.assertIn("新增部署0元", decision["amount_action"])

    def test_latest_dashboard_decision_ignores_stage_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "events/decisions"
            path.mkdir(parents=True)
            (path / "formal.json").write_text(json.dumps({
                "event_type": "FORMAL_DECISION",
                "decision_time_beijing": "2026-09-14T11:20:00+08:00",
                "formal_decision": {
                    "risk_permission": "禁止新增",
                    "main_candidate": "现金｜无机会",
                    "data_as_of_beijing": "2026-09-14T11:20:00+08:00",
                },
            }, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(latest_canonical_formal_decision(root)["risk_permission"], "禁止新增")

    def test_latest_formal_decision_projects_canonical_capital_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "events/decisions"
            path.mkdir(parents=True)
            (path / "formal.json").write_text(json.dumps({
                "event_type": "FORMAL_DECISION",
                "decision_time_beijing": "2026-09-28T22:51:36+08:00",
                "formal_decision": {
                    "risk_permission": "禁止新增",
                    "main_candidate": "800红利低波ETF（159355）",
                    "next_unit_capital_use": "下一单位资本最有效用途：现金21,962.84元；新增金额0元。",
                    "capital_competition": {
                        "new_amount_yuan": 0,
                        "zero_amount_decisive_reason": "广泛风险收缩且无对象通过完整新增许可与Trial/Confirm链。",
                    },
                    "data_as_of_beijing": "2026-09-28T22:51:36+08:00",
                },
            }, ensure_ascii=False), encoding="utf-8")
            result = latest_canonical_formal_decision(root)
            self.assertIn("现金21,962.84元", result["amount_action"])
            self.assertIn("新增金额0.00元", result["amount_action"])
            self.assertEqual(result["decisive_reason"], "广泛风险收缩且无对象通过完整新增许可与Trial/Confirm链。")

    def test_latest_formal_decision_keeps_legacy_display_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "events/decisions"
            path.mkdir(parents=True)
            (path / "formal.json").write_text(json.dumps({
                "event_type": "FORMAL_DECISION",
                "decision_time_beijing": "2026-09-14T11:20:00+08:00",
                "formal_decision": {
                    "risk_permission": "禁止新增",
                    "amount_action": "旧格式动作",
                    "decisive_reason": "旧格式原因",
                },
            }, ensure_ascii=False), encoding="utf-8")
            result = latest_canonical_formal_decision(root)
            self.assertEqual(result["amount_action"], "旧格式动作")
            self.assertEqual(result["decisive_reason"], "旧格式原因")

    def test_position_pnl_is_exact_estimated_or_unknown(self):
        self.assertIn("-10.00元", format_position_pnl({"pnl": -10, "pnl_pct": -2}))
        self.assertIn("估算", format_position_pnl({"market_value": 90, "cost": 1, "quantity": 100}))
        self.assertEqual(format_position_pnl({"market_value": 90}), "—")

    def test_dashboard_cost_price_fallback_is_rendered(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config/market").mkdir(parents=True)
            (root / "config/market/etf_monitor_universe.json").write_text(
                json.dumps({"objects": [{"code": "159999", "name": "测试ETF"}]}), encoding="utf-8"
            )
            rendered = build_dashboard_block(
                {"positions": [{"name": "测试ETF", "code": "159999", "quantity": 100, "cost_price": 1.234, "current_price": 1.250, "market_value": 125.0}],
                 "total_asset": 125.0, "stock_market_value": 125.0},
                {"summary": {}},
                "",
                root,
            )
            self.assertIn("|测试ETF（159999）|100|1.234|1.250|125.00元|—|+1.30%（参考）|无法确认|无法确认|无行情报价|未覆盖|", rendered)

    def test_dashboard_builder_renders_selector_dict_as_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config/market").mkdir(parents=True)
            (root / "config/market/etf_monitor_universe.json").write_text(
                json.dumps({"objects": [{"code": "510300", "name": "沪深300ETF"}]}), encoding="utf-8"
            )
            decision_dir = root / "events/decisions"
            decision_dir.mkdir(parents=True)
            (decision_dir / "formal.json").write_text(json.dumps({
                "event_type": "FORMAL_DECISION",
                "decision_time_beijing": "2026-09-15T10:00:00+08:00",
                "formal_decision": {"risk_permission": "禁止新增", "main_candidate": "现金"},
            }, ensure_ascii=False), encoding="utf-8")
            account = {"positions": [], "total_asset": 1, "stock_market_value": 0}
            result = build_dashboard_block(account, {"risk_permission": "禁止新增"}, "", root)
            self.assertIn("### 当日正式决策索引", result)
            self.assertNotIn("### 最近一次正式决策", result)
            self.assertNotIn("{'risk_permission'", result)

    def test_same_day_index_projects_opportunity_separately(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "events" / "decisions").mkdir(parents=True)
            (root / "data" / "state").mkdir(parents=True)
            (root / "data" / "state" / "CURRENT.json").write_text(json.dumps({
                "generated_at_beijing": "2026-11-26T11:00:00+08:00"
            }), encoding="utf-8")
            (root / "events" / "decisions" / "formal.json").write_text(json.dumps({
                "event_type": "FORMAL_DECISION",
                "decision_id": "fd-1",
                "decision_time_beijing": "2026-11-26T10:58:00+08:00",
                "formal_decision": {
                    "risk_permission": "允许Trial",
                    "main_candidate": "港股通恒生科技ETF华安（520840）",
                    "amount_action": "Trial上限5000元",
                },
                "presentation_binding": {
                    "full_content": """【当前正式判断】
1. 中证银行（159253）、金融ETF（510230）、酒ETF（512690）、100红利（159307）、香港消费ETF鹏华（159265）：继续观察但不追加，逾期Trial不升级Confirm。
2. 机会ETF数量1个：港股通恒生科技ETF华安（520840），建议小额Trial上限5000元。

【最终管理动作】
1. 中证银行（159253）、金融ETF（510230）、酒ETF（512690）、100红利（159307）、香港消费ETF鹏华（159265）：继续观察但不追加。
2. 港股通恒生科技ETF华安（520840）：Trial上限5000元。"""
                },
            }, ensure_ascii=False), encoding="utf-8")
            result = render_same_day_formal_decision_index(root, {})
            self.assertIn("|时间|核心动作|主要标的|资金变化|成交状态|当前状态|", result)
            self.assertIn("港股通恒生科技ETF华安（520840）", result)
            self.assertNotIn("中证银行（159253）、金融ETF（510230）、酒ETF（512690）、100红利（159307）、香港消费ETF鹏华（159265）", next(line for line in result.splitlines() if line.startswith("|10:58|")).split("|")[3])

    def test_same_day_index_accepts_bare_code_action_formats(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "events" / "decisions").mkdir(parents=True)
            (root / "data" / "state").mkdir(parents=True)
            (root / "data" / "state" / "CURRENT.json").write_text(json.dumps({
                "generated_at_beijing": "2026-12-22T15:00:00+08:00"
            }), encoding="utf-8")
            (root / "events" / "decisions" / "bare.json").write_text(json.dumps({
                "event_type": "FORMAL_DECISION",
                "decision_id": "fd-bare",
                "decision_time_beijing": "2026-12-22T14:27:00+08:00",
                "presentation_binding": {
                    "full_content": """【最终管理动作】
1. 新建159565汽车零部件ETF易方达Trial 5,000元。
2. 513630港股低波红利ETF摩根：新建Trial 5,000元；515880通信ETF国泰全部退出11,700份。"""
                },
            }, ensure_ascii=False), encoding="utf-8")
            result = render_same_day_formal_decision_index(root, {})
            self.assertIn("汽车零部件ETF易方达（159565）", result)
            self.assertIn("港股低波红利ETF摩根（513630）", result)
            self.assertIn("通信ETF国泰（515880）", result)
            self.assertEqual(result.count("|新建 Trial|"), 2)
            self.assertEqual(sum("|全部退出|" in line for line in result.splitlines()), 1)

    def test_same_day_index_resolves_code_only_target_and_compacts_exit_funding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "events" / "decisions").mkdir(parents=True)
            (root / "data" / "state").mkdir(parents=True)
            (root / "config" / "market").mkdir(parents=True)
            (root / "config/market/etf_monitor_universe.json").write_text(json.dumps({
                "objects": [{"code": "159327", "name": "半导体设备ETF万家"}]
            }, ensure_ascii=False), encoding="utf-8")
            (root / "data/state/CURRENT.json").write_text(json.dumps({
                "generated_at_beijing": "2026-12-23T11:00:00+08:00"
            }), encoding="utf-8")
            (root / "events/decisions/formal.json").write_text(json.dumps({
                "event_type": "FORMAL_DECISION",
                "decision_id": "fd-code-only",
                "decision_time_beijing": "2026-12-23T10:58:00+08:00",
                "presentation_binding": {
                    "full_content": "【最终管理动作】\n1. 159327：全部退出。"
                }
            }, ensure_ascii=False), encoding="utf-8")
            result = render_same_day_formal_decision_index(root, {})
            row = next(line for line in result.splitlines() if line.startswith("|10:58|"))
            self.assertIn("|全部退出|半导体设备ETF万家（159327）|全部退出|", row)
            self.assertNotIn("建议卖出全部可卖份额", row)
            self.assertNotEqual(canonical_security_display("159327", root), "（159327）")

    def test_same_day_index_uses_final_management_actions_not_opportunity_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "events" / "decisions").mkdir(parents=True)
            (root / "data" / "state").mkdir(parents=True)
            (root / "data" / "state" / "CURRENT.json").write_text(json.dumps({
                "generated_at_beijing": "2026-11-26T14:30:00+08:00"
            }), encoding="utf-8")
            (root / "events" / "decisions" / "formal.json").write_text(json.dumps({
                "event_type": "FORMAL_DECISION",
                "decision_id": "fd-1425",
                "decision_time_beijing": "2026-11-26T14:25:00+08:00",
                "formal_decision": {
                    "main_candidate": "恒生中国企业ETF易方达（510900）",
                    "risk_permission": "允许Trial",
                },
                "presentation_binding": {
                    "full_content": """【机会ETF】
机会ETF数量1个：恒生中国企业ETF易方达（510900）。

【最终管理动作】
1. 卫星ETF（159206）：建议全部卖出4900份，资金回现金；实际释放尚未确认。
2. 恒生中国企业ETF易方达（510900）：Trial上限5000元，实际新增部署0元，须人工确认。"""
                },
            }, ensure_ascii=False), encoding="utf-8")
            result = render_same_day_formal_decision_index(root, {})
            rows = [line for line in result.splitlines() if line.startswith("|14:25|")]
            row = next(line for line in rows if "510900" in line)
            self.assertIn("恒生中国企业ETF易方达（510900）", row.split("|")[3])
            self.assertIn("新建 Trial", row.split("|")[2])
            self.assertIn("未确认", row.split("|")[5])

    def test_same_day_index_emits_separate_rows_for_mixed_core_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "events" / "decisions").mkdir(parents=True)
            (root / "data" / "state").mkdir(parents=True)
            (root / "data" / "state" / "CURRENT.json").write_text(json.dumps({
                "generated_at_beijing": "2026-11-26T14:30:00+08:00"
            }), encoding="utf-8")
            (root / "events" / "decisions" / "mixed.json").write_text(json.dumps({
                "event_type": "FORMAL_DECISION",
                "decision_id": "fd-mixed",
                "decision_time_beijing": "2026-11-26T14:25:00+08:00",
                "formal_decision": {"main_candidate": "恒生消费ETF景顺（513970）"},
                "presentation_binding": {
                    "full_content": "【最终管理动作】\\n1. 恒生消费ETF景顺（513970）：新建Trial 5,000元；2. 半导体设备ETF万家（159327）：全部退出5,500份。"
                }
            }, ensure_ascii=False), encoding="utf-8")
            result = render_same_day_formal_decision_index(root, {})
            rows = [line for line in result.splitlines() if line.startswith("|14:25|")]
            self.assertEqual(len(rows), 2)
            self.assertTrue(any("|新建 Trial|" in row and "513970" in row for row in rows))
            self.assertTrue(any("|全部退出|" in row and "159327" in row for row in rows))
            self.assertNotIn("退出/释放", result)
            self.assertNotIn("部分释放", result)
    def test_trade_correction_writer_has_no_dashboard_destination(self):
        source = (ROOT / "scripts/apply_trade_fact_correction.py").read_text(encoding="utf-8")
        self.assertNotIn("upsert_formal_line(ROOT, DASHBOARD", source)


    def test_legacy_literal_newlines_are_recovered_as_real_markdown(self):
        legacy = "# ETF当前状态_DASHBOARD\\n\\n## 云端实时状态（自动同步）\\n\\n|标的|数量|\\n|-|-|\\n|黄金ETF（518880）|500|\\n\\n## 当前状态使用边界\\n\\n### 下一关键节点\\n- 下一A股交易日：2026-09-04"
        result = normalize_dashboard_projection(legacy, Path("."), {"updated_at": "2026-09-03T11:21:20+08:00"})
        self.assertGreater(len(result.splitlines()), 1)
        self.assertNotIn("\\n", result)
        self.assertEqual(result.splitlines()[0], "# ETF当前状态_DASHBOARD")
        self.assertIn("## 云端实时状态（自动同步）", result.splitlines())
        self.assertIn("|标的|数量|", result.splitlines())
        self.assertIn("## 当前状态使用边界", result.splitlines())

    def test_dashboard_newline_normalization_is_idempotent(self):
        legacy = "# ETF当前状态_DASHBOARD\\n\\n## 云端实时状态（自动同步）\\n\\n### 当前持仓事实"
        once = normalize_dashboard_projection(legacy, Path("."), {"updated_at": "2026-09-03T11:21:20+08:00"})
        twice = normalize_dashboard_projection(once, Path("."), {"updated_at": "2026-09-03T11:21:20+08:00"})
        self.assertEqual(once, twice)
        self.assertNotIn("\\n", twice)

    def test_current_dashboard_is_real_multiline_markdown(self):
        dashboard = (ROOT / "ETF当前状态_DASHBOARD.md").read_text(encoding="utf-8")
        self.assertGreater(len(dashboard.splitlines()), 1)
        self.assertNotIn("\\\\n", dashboard)
        self.assertIn("# ETF当前状态_DASHBOARD", dashboard.splitlines())
        self.assertIn("## 云端实时状态（自动同步）", dashboard.splitlines())

    def test_old_decision_is_historical_when_account_positions_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            decision_dir = root / "events/decisions"
            state_dir = root / "data/state"
            decision_dir.mkdir(parents=True)
            state_dir.mkdir(parents=True)
            (decision_dir / "formal.json").write_text(json.dumps({
                "event_type": "FORMAL_DECISION",
                "decision_time_beijing": "2026-10-13T07:59:54+08:00",
                "formal_decision": {
                    "risk_permission": "禁止新增",
                    "lifecycle": {
                        "宁德时代（300750）": "持有管理",
                        "纳指ETF（159941）": "持有管理",
                    },
                    "data_as_of_beijing": "2026-10-13T07:59:54+08:00",
                },
            }, ensure_ascii=False), encoding="utf-8")
            (state_dir / "account_fact.json").write_text(json.dumps({
                "updated_at": "2026-10-16T15:00:00+08:00",
                "positions": [{"code": "159941", "name": "纳指ETF"}],
            }, ensure_ascii=False), encoding="utf-8")
            result = latest_canonical_formal_decision(root)
            self.assertEqual(result["_current_applicability"], "HISTORICAL")
            rendered = render_decision_projection(result)
            self.assertIn("历史正式决策", rendered)
            self.assertIn("不作为当前权限或当前持仓状态", rendered)

    def test_newest_completed_formal_report_supersedes_old_decision_fact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            decision_dir = root / "events/decisions"
            review_dir = root / "events/reviews"
            state_dir = root / "data/state"
            decision_dir.mkdir(parents=True)
            review_dir.mkdir(parents=True)
            state_dir.mkdir(parents=True)
            (decision_dir / "old.json").write_text(json.dumps({
                "event_type": "FORMAL_DECISION",
                "decision_time_beijing": "2026-10-13T07:59:54+08:00",
                "formal_decision": {
                    "risk_permission": "禁止新增",
                    "main_candidate": "旧现金",
                    "lifecycle": {"宁德时代（300750）": "持有管理"},
                },
            }, ensure_ascii=False), encoding="utf-8")
            (review_dir / "formal_new.json").write_text(json.dumps({
                "event_type": "FORMAL_DECISION_REPORT",
                "reviewed_at_beijing": "2026-10-18T09:52:07+08:00",
                "formal_decision": {"answers": {
                    "RISK_PERMISSION": {"final_action": "禁止新增"},
                    "MAIN_CANDIDATE": {"candidate_name": "现金"},
                    "NEXT_UNIT_CAPITAL_USE": {
                        "final_action": "现金",
                        "new_amount_yuan": 0,
                        "selected_state_reason": "现金优先",
                    },
                    "HOLDING:159941": {"final_action": "HOLD"},
                    "HOLDING:159981": {"final_action": "HOLD"},
                    "HOLDING:159992": {"final_action": "EXIT"},
                }},
            }, ensure_ascii=False), encoding="utf-8")
            (state_dir / "account_fact.json").write_text(json.dumps({
                "updated_at": "2026-10-16T15:00:00+08:00",
                "positions": [
                    {"code": "159941"}, {"code": "159981"}, {"code": "159992"}
                ],
            }), encoding="utf-8")
            result = latest_canonical_formal_decision(root)
            self.assertTrue(result["_decision_path"].endswith("events/reviews/formal_new.json"))
            self.assertEqual(result["_current_applicability"], "CURRENT")
            self.assertEqual(result["main_candidate"], "现金")
            self.assertIn("159992：EXIT", result["lifecycle"])



    def test_direct_completion_report_projects_actual_decision_sections_and_staleness(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            review_dir = root / "events/reviews"
            state_dir = root / "data/state"
            review_dir.mkdir(parents=True)
            state_dir.mkdir(parents=True)
            body = """【当前正式判断】

现金优先、持仓管理优先，不新增部署。Trial不授予，Confirm不授予；建议新增部署0元，实际释放0份。

【全市场机会与资本竞争】

现金保留优于新增部署；当前没有合格替代机会胜出现金，也没有持仓追加胜出现金。

【全部实际持仓】

纳指ETF（159941）：继续持有观察，不追加、不主动减持。继续占资优势尚未充分证明。
能源化工（159981）：继续持有观察，暂不追加。暂无明确破位。
创新药（159992）：继续持有管理，不追加、不主动退出。成长弱势仍在。

【执行边界】

本次仅形成管理建议。"""
            (review_dir / "formal_direct.json").write_text(json.dumps({
                "event_type": "FORMAL_DECISION_REPORT",
                "reviewed_at_beijing": "2026-10-30T11:02:29+08:00",
                "presentation_binding": {"full_content": body},
            }, ensure_ascii=False), encoding="utf-8")
            (state_dir / "account_fact.json").write_text(json.dumps({
                "updated_at": "2026-10-30T15:17:00+08:00",
                "positions": [
                    {"code": "159941"}, {"code": "159981"}, {"code": "159992"}
                ],
            }), encoding="utf-8")
            decision = latest_canonical_formal_decision(root)
            self.assertIn("Trial不授予", decision["risk_permission"])
            self.assertIn("无新的主候选", decision["main_candidate"])
            self.assertIn("新增部署0元", decision["amount_action"])
            self.assertIn("现金保留优于新增部署", decision["decisive_reason"])
            self.assertIn("纳指ETF（159941）：继续持有观察", decision["lifecycle"])
            self.assertEqual(decision["_current_applicability"], "HISTORICAL")
            self.assertIn("尚未纳入", decision["_stale_reason"])


    def test_intraday_decision_before_close_account_fact_is_not_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            decisions = root / "events" / "decisions"
            state = root / "data" / "state"
            decisions.mkdir(parents=True)
            state.mkdir(parents=True)
            (decisions / "formal_intraday.json").write_text(json.dumps({
                "event_type": "FORMAL_DECISION",
                "market_date": "2026-11-04",
                "decision_time_beijing": "2026-11-04T14:30:00+08:00",
                "formal_decision": {
                    "risk_permission": "保守",
                    "main_candidate": "现金",
                    "data_as_of_beijing": "2026-11-04T14:23:00+08:00",
                },
            }, ensure_ascii=False), encoding="utf-8")
            (state / "account_fact.json").write_text(json.dumps({
                "updated_at": "2026-11-04T15:00:00+08:00",
                "source": "BROKER_HOLDINGS_AND_TRADE_SCREENSHOTS_20261104_1745_USER_CONFIRMED_CLOSE",
                "positions": [],
            }), encoding="utf-8")
            decision = latest_canonical_formal_decision(root)
            self.assertEqual(decision["_current_applicability"], "CURRENT")
            self.assertEqual(decision["_stale_reason"], "")


    def test_formal_report_uses_market_date_from_source_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reviews = root / "events" / "reviews"
            state = root / "data" / "state"
            requests = root / "requests" / "live_snapshot"
            reviews.mkdir(parents=True)
            state.mkdir(parents=True)
            requests.mkdir(parents=True)
            completion_rel = "requests/live_snapshot/fd_20261104_142657__scheduled_review_completion.json"
            (requests / "fd_20261104_142657__scheduled_review_completion.json").write_text(
                json.dumps({
                    "market_date": "2026-11-04",
                    "requested_at_beijing": "2026-11-04T14:26:57+08:00",
                }),
                encoding="utf-8",
            )
            (reviews / "formal_auto-20261104-142657.json").write_text(
                json.dumps({
                    "event_type": "FORMAL_DECISION",
                    "reviewed_at_beijing": "2026-11-04T14:26:57+08:00",
                    "source_completion_path": completion_rel,
                    "formal_decision": {"risk_permission": "保守"},
                    "presentation_binding": {"full_content": "test"},
                }),
                encoding="utf-8",
            )
            (state / "account_fact.json").write_text(
                json.dumps({
                    "updated_at": "2026-11-04T15:00:00+08:00",
                    "source": "BROKER_HOLDINGS_AND_TRADE_SCREENSHOTS_20261104_1745_USER_CONFIRMED_CLOSE",
                    "positions": [],
                }),
                encoding="utf-8",
            )
            decision = latest_canonical_formal_decision(root)
            self.assertEqual(decision["_event_market_date"], "2026-11-04")
            self.assertEqual(decision["_current_applicability"], "CURRENT")



class DashboardExecutionAttributionRegressionTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.write("data/state/CURRENT.json", {"market_date": "2026-12-29"})

    def write(self, relative, data):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def completion(self, node, lines, prefix="etf-formal"):
        stem = f"{prefix}-20261229-{node}"
        self.write(f"requests/live_snapshot/{stem}__scheduled_review_completion.json", {
            "task_name": "ETF正式决策", "report_type": "ETF_FORMAL_DECISION",
            "final_content": "【最终管理动作】\n" + "\n".join(lines) + "\n【执行边界】",
        })
        return stem

    def fill(self, name, code, side, stem="", time="14:33:49", path=None, status="EXECUTED"):
        decision = "FORMAL_COMPLETION:" + stem if stem else ""
        self.write(f"events/trades/{path or name}.json", {
            "event_id": name, "code": code, "side": side, "execution_status": status,
            "execution_date": "2026-12-29", "executed_at_beijing": f"2026-12-29T{time}+08:00",
            "linked_decision_id": decision,
            "execution_attribution": {"status": "READY", "decision_id": decision} if decision else {},
        })

    def render(self):
        return render_same_day_formal_decision_index(self.root, {})

    def test_three_earlier_exits_do_not_inherit_the_one_executed_sell(self):
        for node in ("085713", "100013", "110434", "133250"):
            sell = self.completion(node, ["1. 机器人ETF易方达（159530）：全部退出。"])
        buy = self.completion("142713", ["1. 300自由现金流ETF摩根（563900）：新建 Trial，5,000元。"])
        self.fill("sale", "159530", "SELL", sell, "13:42:35")
        self.fill("buy", "563900", "BUY", buy)
        rows = [line for line in self.render().splitlines() if re.match(r"\|\d\d:\d\d\|", line)]
        confirmed = [line.split("|")[1] for line in rows if "归因已确认" in line]
        self.assertEqual(confirmed, ["13:32", "14:27"])
        self.assertEqual(len(rows), 5)
        self.assertTrue(all("本判断未确认成交" in row for row in rows[:3]))

    def test_unlinked_and_wrong_side_are_separate_and_duplicates_do_not_count(self):
        stem = self.completion("133250", [
            "1. 机器人ETF易方达（159530）：全部退出。",
            "2. 300自由现金流ETF摩根（563900）：新建 Trial，5,000元。",
        ])
        self.fill("opposite", "159530", "BUY", stem)
        self.fill("unbound", "563900", "BUY")
        self.fill("unbound", "563900", "BUY", path="stale-copy")
        self.fill("retired", "563900", "BUY", stem, status="SUPERSEDED")
        output = self.render()
        self.assertNotIn("归因已确认", output)
        self.assertIn("未关联到唯一正式动作：2 笔", output)

    def test_explicit_canonical_event_and_its_frozen_body_are_one_decision(self):
        lines = ["1. 机器人ETF易方达（159530）：全部退出。"]
        stem = self.completion("133250", lines)
        self.write("events/reviews/formal_example.json", {
            "event_type": "FORMAL_DECISION_REPORT", "decision_id": "canonical-event",
            "decision_time_beijing": "2026-12-29T13:32:50+08:00",
            "source_completion_path": f"requests/live_snapshot/{stem}__scheduled_review_completion.json",
            "final_content": "【最终管理动作】\n" + "\n".join(lines) + "\n【执行边界】",
        })
        self.fill("sale", "159530", "SELL", stem)
        self.assertEqual(self.render().count("|13:32|"), 1)
        self.assertEqual(self.render().count("归因已确认"), 1)

    def test_fill_cannot_be_attributed_to_future_decision_or_two_candidate_actions(self):
        stem = self.completion("133250", [
            "1. 300自由现金流ETF摩根（563900）：新建 Trial，5,000元。",
            "2. 300自由现金流ETF摩根（563900）：升级 Confirm，10,000元。",
            "3. 机器人ETF易方达（159530）：全部退出。",
        ])
        self.fill("ambiguous", "563900", "BUY", stem)
        self.fill("future_link", "159530", "SELL", stem, "11:30:00")
        self.assertNotIn("归因已确认", self.render())
        self.assertIn("未关联到唯一正式动作：2 笔", self.render())


if __name__ == "__main__":
    unittest.main()


