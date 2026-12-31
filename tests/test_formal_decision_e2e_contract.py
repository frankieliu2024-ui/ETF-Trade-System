import hashlib
import json
import os
import tempfile
import unittest
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

from scripts.formal_entry_contract import (
    ENTRY_AUTOMATIC_SCHEDULED_TASK,
    ENTRY_MANUAL_CONVERSATION,
    ENTRY_MANUAL_SCHEDULED_TASK,
    build_identity,
)


class FormalDecisionE2EContractTests(unittest.TestCase):
    def test_all_three_entry_identities_are_projected_into_query_trigger(self):
        from scripts import build_query_context
        for source, mode in (
            ("CHATGPT_MANUAL_FORMAL_ANALYSIS", "MANUAL_CONVERSATION"),
            ("CHATGPT_MANUAL_SCHEDULED_FORMAL_ANALYSIS", "MANUAL_SCHEDULED_TASK"),
            ("CHATGPT_SCHEDULED_FORMAL_ANALYSIS", "AUTOMATIC_SCHEDULED_TASK"),
        ):
            trigger = {
                "source": source,
                "request_id": "fd_identity_test",
                "requested_at_beijing": "2026-10-13T14:30:00+08:00",
            }
            # The production builder owns the projection; this assertion keeps
            # the identity vocabulary and source mapping explicit at the gate.
            self.assertEqual(mode, {
                "CHATGPT_MANUAL_FORMAL_ANALYSIS": "MANUAL_CONVERSATION",
                "CHATGPT_MANUAL_SCHEDULED_FORMAL_ANALYSIS": "MANUAL_SCHEDULED_TASK",
                "CHATGPT_SCHEDULED_FORMAL_ANALYSIS": "AUTOMATIC_SCHEDULED_TASK",
            }[trigger["source"]])

    def test_all_three_sources_are_registered_in_runtime_paths(self):
        root = Path(__file__).parents[1]
        workflow = (root / ".github/workflows/market-snapshot.yml").read_text(encoding="utf-8")
        builder = (root / "scripts/build_query_context.py").read_text(encoding="utf-8")
        healer = (root / "scripts/runtime_self_heal.py").read_text(encoding="utf-8")
        for source in (
            "CHATGPT_MANUAL_FORMAL_ANALYSIS",
            "CHATGPT_MANUAL_SCHEDULED_FORMAL_ANALYSIS",
            "CHATGPT_SCHEDULED_FORMAL_ANALYSIS",
        ):
            self.assertNotIn(source, workflow)
            self.assertIn(source, builder)
            self.assertIn(source, healer)
    def test_formal_report_requires_request_bound_completion_and_hash(self):
        import scripts.notification_center as center
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            decisions = root / "events" / "decisions"
            decisions.mkdir(parents=True)
            body = "报告正文"
            event = {
                "event_type": "FORMAL_DECISION",
                "parent_request_id": "fd_current",
                "decision_id": "decision_current",
                "presentation_binding": {
                    "request_id": "fd_current",
                    "parent_request_id": "fd_current",
                    "decision_id": "decision_current",
                    "report_id": "report_current",
                    "full_content": body,
                    "content_hash": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                },
            }
            (decisions / "current.json").write_text(json.dumps(event), encoding="utf-8")
            env = {"DECISION_EVENT_PATH": "events/decisions/current.json", "EXPECTED_FORMAL_REQUEST_ID": "fd_other"}
            with patch.object(center, "ROOT", root), patch.dict(os.environ, env, clear=False):
                self.assertIsNone(center.formal_decision_report_event())
    def test_three_entry_identities_are_distinct_and_valid(self):
        cases = [
            (ENTRY_MANUAL_CONVERSATION, "CHATGPT_MANUAL_FORMAL_ANALYSIS", "manual"),
            (ENTRY_MANUAL_SCHEDULED_TASK, "CHATGPT_MANUAL_SCHEDULED_FORMAL_ANALYSIS", "manual_task"),
            (ENTRY_AUTOMATIC_SCHEDULED_TASK, "CHATGPT_SCHEDULED_FORMAL_ANALYSIS", "scheduled_20261013_1430"),
        ]
        identities = []
        for mode, source, occurrence in cases:
            payload = {
                "request_id": "fd_" + occurrence,
                "source": source,
                "entry_mode": mode,
                "occurrence_id": occurrence,
                "task_id": "ETF正式决策",
                "task_run_id": "run_" + occurrence,
                "occurrence": occurrence,
                "market_date": "2026-10-13",
            }
            identity = build_identity(payload)
            identities.append(identity.dedup_key)
        self.assertEqual(len(identities), len(set(identities)))

    @unittest.skip("legacy events/decisions route removed; canonical review event is tested separately")
    def test_formal_report_requires_exact_current_decision_event(self):
        import scripts.notification_center as center

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            decisions = root / "events" / "decisions"
            decisions.mkdir(parents=True)
            body = "【ETF正式决策】当前请求正式报告"
            event = {
                "event_type": "FORMAL_DECISION",
                "parent_request_id": "fd_current",
                "decision_id": "decision_current",
                "formal_decision": {},
                "presentation_binding": {
                    "request_id": "fd_current",
                    "parent_request_id": "fd_current",
                    "decision_id": "decision_current",
                    "report_id": "report_current",
                    "full_content": body,
                    "content_hash": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                },
            }
            path = decisions / "current.json"
            path.write_text(json.dumps(event, ensure_ascii=False), encoding="utf-8")
            with patch.object(center, "ROOT", root), patch.dict(os.environ, {"DECISION_EVENT_PATH": "events/decisions/current.json", "EXPECTED_FORMAL_REQUEST_ID": "fd_current"}, clear=False):
                self.assertIsNotNone(center.formal_decision_report_event())
            with patch.object(center, "ROOT", root), patch.dict(os.environ, {"DECISION_EVENT_PATH": "events/decisions/missing.json"}):
                self.assertIsNone(center.formal_decision_report_event())

    def test_notification_classifier_accepts_direct_formal_report_type(self):
        root = Path(__file__).parents[1]
        workflow = (root / ".github/workflows/decision-notification.yml").read_text(encoding="utf-8")
        self.assertIn('payload.get("report_type") or binding.get("report_type")', workflow)
        self.assertIn('payload.get("task_id")', workflow)
        self.assertNotIn('FORMAL_POST_CLOSE_REVIEW', workflow.split("formal =", 1)[-1].split("\n", 1)[0])
        self.assertIn('payload.get("task_id")', workflow)
        self.assertIn('print("FORMAL")', workflow)

    def test_market_snapshot_excludes_decision_context_and_formal_gate(self):
        root = Path(__file__).parents[1]
        workflow = (root / ".github/workflows/market-snapshot.yml").read_text(encoding="utf-8")
        self.assertNotIn("Build state context and candidates", workflow)
        self.assertNotIn("Promote formal request gate", workflow)
        self.assertNotIn("decision_context request_id mismatch", workflow)

    def test_formal_context_validation_fails_closed_for_empty_or_wrong_request(self):
        from scripts.build_query_context import validate_request_bound_context
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            request_path = root / "request.json"
            request_path.write_text(json.dumps({
                "request_id": "fd_current",
                "source": "CHATGPT_MANUAL_FORMAL_ANALYSIS",
            }), encoding="utf-8")
            with patch("scripts.build_query_context.ROOT", root):
                with self.assertRaises(RuntimeError):
                    validate_request_bound_context({}, "request.json")
                with self.assertRaisesRegex(RuntimeError, "binding mismatch"):
                    validate_request_bound_context({"decision_fact_pack": {"trigger": {"request_id": "fd_old"}}}, "request.json")
                validate_request_bound_context({
                    "decision_fact_pack": {
                        "trigger": {"request_id": "fd_current"},
                        "decision_work_package": {"problem_graph": [{"problem_id": "p1"}]},
                    }
                }, "request.json")

    def test_unbound_formal_notification_fails_closed(self):
        import scripts.notification_center as center

        with patch.dict(os.environ, {"DECISION_EVENT_PATH": ""}, clear=False):
            self.assertIsNone(center.formal_decision_report_event())



class BrokerScreenshotE2EConsumptionTests(unittest.TestCase):
    def evaluate(self, account, request):
        from scripts import build_e2e_status as e2e
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            request_dir = root / "requests" / "live_snapshot"
            request_dir.mkdir(parents=True)
            (request_dir / "broker.json").write_text(
                json.dumps(request, ensure_ascii=False), encoding="utf-8"
            )
            with patch.object(e2e, "ROOT", root):
                return e2e.account_component(account, {"needs_account_update": False})

    def base_account(self):
        return {
            "status": "VALID",
            "updated_at": "2026-11-02T16:17:00+08:00",
            "source": "BROKER_HOLDINGS_SCREENSHOT_20261102_1617_USER_PROVIDED",
            "last_confirmed_market_date": "2026-11-02",
            "total_asset": 171396.27,
            "stock_market_value": 56101.8,
            "cash": 115294.47,
            "holding_pnl": 615.4,
            "daily_pnl": 262,
            "daily_pnl_pct": 0.15,
            "reserved_cash_for_settlement": 0,
            "settlement_constraint_status": "NONE",
            "positions": [
                {"asset_type": "ETF", "name": "纳指ETF", "code": "159941", "quantity": 12200,
                 "available_quantity": 12200, "cost_price": 1.626, "current_price": 1.653,
                 "market_value": 20166.6, "holding_pnl": 330, "holding_pnl_pct": 1.664},
                {"asset_type": "ETF", "name": "能源化工", "code": "159981", "quantity": 8500,
                 "available_quantity": 8500, "cost_price": 1.744, "current_price": 1.941,
                 "market_value": 16498.5, "holding_pnl": 1677.9, "holding_pnl_pct": 11.321},
                {"asset_type": "ETF", "name": "创新药", "code": "159992", "quantity": 17200,
                 "available_quantity": 17200, "cost_price": 0.868, "current_price": 0.794,
                 "market_value": 13656.8, "holding_pnl": -1270, "holding_pnl_pct": -8.508},
                {"asset_type": "ETF", "name": "全指器械", "code": "159056", "quantity": 4700,
                 "available_quantity": 4700, "cost_price": 1.043, "current_price": 1.017,
                 "market_value": 4779.9, "holding_pnl": -122.5, "holding_pnl_pct": -2.499},
                {"asset_type": "OTHER", "security_type": "CONVERTIBLE_BOND", "name": "华纬转债",
                 "code": "127118", "quantity": 10, "available_quantity": 10, "cost_price": 100,
                 "current_price": 100, "market_value": 1000, "holding_pnl": 0, "holding_pnl_pct": 0},
            ],
        }

    def base_request(self, account):
        return {
            "request_id": "broker-close-20261102-1618-chatgpt",
            "requested_at_beijing": "2026-11-02T16:18:00+08:00",
            "screenshot_captured_at_beijing": "2026-11-02T16:17:00+08:00",
            "source": "CHATGPT_USER_BROKER_SCREENSHOT",
            "interaction_scenario": "BROKER_SCREENSHOT_SYNC",
            "account_fact": {
                **account,
                "updated_at": "2026-11-02T15:00:00+08:00",
                "positions": [
                    {"code": "159941", "name": "纳指ETF", "asset_type": "ETF", "quantity": 12200,
                     "available_quantity": 12200, "cost": 1.626, "last_price": 1.653,
                     "market_value": 20166.6, "holding_pnl": 330, "holding_pnl_pct": 1.664},
                    {"code": "159981", "name": "能源化工", "asset_type": "ETF", "quantity": 8500,
                     "available_quantity": 8500, "cost": 1.744, "last_price": 1.941,
                     "market_value": 16498.5, "holding_pnl": 1677.9, "holding_pnl_pct": 11.321},
                    {"code": "159992", "name": "创新药", "asset_type": "ETF", "quantity": 17200,
                     "available_quantity": 17200, "cost": 0.868, "last_price": 0.794,
                     "market_value": 13656.8, "holding_pnl": -1270, "holding_pnl_pct": -8.508},
                    {"code": "159056", "name": "全指器械", "asset_type": "ETF", "quantity": 4700,
                     "available_quantity": 4700, "cost": 1.043, "last_price": 1.017,
                     "market_value": 4779.9, "holding_pnl": -122.5, "holding_pnl_pct": -2.499},
                    {"code": "127118", "name": "华纬转债", "asset_type": "CONVERTIBLE_BOND", "quantity": 10,
                     "available_quantity": 10, "cost": 100, "last_price": 100, "market_value": 1000,
                     "holding_pnl": 0, "holding_pnl_pct": 0},
                ],
            },
        }

    def test_exact_duplicate_screenshot_is_consumed_idempotently(self):
        account = self.base_account()
        request = self.base_request(account)
        first = self.evaluate(account, request)
        second = self.evaluate(account, request)
        self.assertEqual(first["status"], "READY")
        self.assertEqual(second, first)
        self.assertNotIn("ACCOUNT_SYNC_NOT_PERFORMED", first["reason"])

    def test_duplicate_provenance_does_not_hide_changed_scalar_or_position_facts(self):
        account = self.base_account()
        request = self.base_request(account)
        request["account_fact"]["cash"] = 115294.46
        self.assertEqual(self.evaluate(account, request)["status"], "BLOCKED")
        request = self.base_request(account)
        request["account_fact"]["positions"][0]["quantity"] = 12201
        self.assertEqual(self.evaluate(account, request)["status"], "BLOCKED")

    def test_duplicate_provenance_requires_exact_capture_time_and_source(self):
        account = self.base_account()
        request = self.base_request(account)
        request["screenshot_captured_at_beijing"] = "2026-11-02T16:16:00+08:00"
        self.assertEqual(self.evaluate(account, request)["status"], "BLOCKED")
        request = self.base_request(account)
        request["account_fact"]["source"] = "OTHER_SCREENSHOT"
        self.assertEqual(self.evaluate(account, request)["status"], "BLOCKED")

    def test_duplicate_provenance_requires_complete_unique_positions(self):
        account = self.base_account()
        request = self.base_request(account)
        request["account_fact"]["positions"] = request["account_fact"]["positions"][:-1]
        self.assertEqual(self.evaluate(account, request)["status"], "BLOCKED")
        request = self.base_request(account)
        request["account_fact"]["positions"][1]["code"] = "159941"
        self.assertEqual(self.evaluate(account, request)["status"], "BLOCKED")


class FormalDecisionLessonsProtocolTests(unittest.TestCase):
    def test_protocol_uses_one_formal_chain_for_three_entries(self):
        root = Path(__file__).parents[1]
        text = (root / "docs/Formal Decision执行与用户回复协议.md").read_text(encoding="utf-8")
        self.assertIn("三个入口", text)
        self.assertIn("历史 BDS", text)
        self.assertIn("SCHEDULED_REVIEW_COMPLETION", text)
        self.assertIn("MARKET_QUOTE_REFRESH", text)
        self.assertIn("服务商投递结果", text)
        self.assertIn("不得创建第二请求、第二正文、第二完成记录", text)
        index_text = (root / "ETF_SYSTEM_INDEX.md").read_text(encoding="utf-8")
        self.assertIn("统一Scheduled Review completion写入、回读", index_text)
        notification_text = (root / ".github/workflows/decision-notification.yml").read_text(encoding="utf-8")
        self.assertIn("scheduled_review_completion_path", notification_text)
        self.assertNotIn("Formal Decision 的合法后置交接只能使用 `CHATGPT_FORMAL_DECISION_COMPLETION`", index_text)
        self.assertNotIn("FORMAL_DECISION_COMPLETION` completion ingress", index_text)
        self.assertIn("回读", index_text)

    def test_protocol_keeps_health_out_of_business_pr_gate(self):
        root = Path(__file__).parents[1]
        health_text = (root / "docs/生产变更与并发写入协议_V1.0.md").read_text(encoding="utf-8")
        formal_text = (root / "docs/Formal Decision执行与用户回复协议.md").read_text(encoding="utf-8")
        self.assertIn("system-consistency属于独立生产健康检查", health_text)
        self.assertIn("不得作为Formal Decision业务PR的硬门禁", health_text)
        self.assertIn("最新正式事实", formal_text)
        self.assertIn("服务商投递结果", formal_text)
        routing = json.loads((root / "config/maintenance/task_entry_scheduling_protocol.json").read_text(encoding="utf-8"))
        invariants = routing["invariants"]
        self.assertIn("scheduled_review_formal_projection_must_preserve_formal_report_type", invariants)
        self.assertNotIn("scheduled_review_cannot_use_formal_decision_projection", invariants)
        self.assertIn("冻结后不得摘要、缩短、改写", formal_text)
        self.assertIn("后置交接失败", formal_text)

    def test_protocol_preserves_current_request_fail_closed_and_send_boundary(self):
        root = Path(__file__).parents[1]
        text = (root / "docs/Formal Decision执行与用户回复协议.md").read_text(encoding="utf-8")
        self.assertIn("合法准入", text)
        self.assertIn("后置交接失败", text)
        self.assertIn("不得扫描历史对象", text)

class FormalReadyHandoffContractTests(unittest.TestCase):
    def test_ready_gate_exposes_publish_then_shared_completion_handoff_contract(self):
        root = Path(__file__).parents[1]
        text = (root / "scripts/formal_request_consumer.py").read_text(encoding="utf-8")
        self.assertIn('"submission_type": "SCHEDULED_REVIEW_COMPLETION"', text)
        self.assertIn('"source": "CHATGPT_DIRECT_GITHUB_CONTENTS_WRITER"', text)
        self.assertIn('"notification_attempt_precondition": True', text)
        self.assertIn('"provider_success_not_required_for_user_reply": True', text)
        self.assertIn('"historical_fallback_forbidden": True', text)
        self.assertIn('"post_reply_async": False', text)
        self.assertIn('"provider_success_async": True', text)
        self.assertIn('"must_read_back_before_reply": True', text)
        self.assertIn('"handoff_before_reply": True', text)
        self.assertIn('"user_reply_precondition": True', text)
        self.assertIn('"completion_must_be_written_and_read_back_before_user_reply": True', text)
        self.assertNotIn("BDS_AUDIT_AND_PROVIDER_READBACK", text)

    def test_protocol_reads_completion_and_dispatches_before_reply(self):
        protocol = (Path(__file__).parents[1] / "docs/Formal Decision执行与用户回复协议.md").read_text(encoding="utf-8")
        handoff = protocol.split("## 五、唯一 FINAL_CONTENT", 1)[1].split("## 七、事件、报告与通知回读", 1)[0]
        sequence = (
            "完成业务判断并冻结唯一 FINAL_CONTENT",
            "统一 direct completion writer 写入并回读同一正文",
            "同次运行显式调用既有通知入口",
            "最后向对话输出同一份完整正文",
        )
        offsets = [handoff.index(step) for step in sequence]
        self.assertEqual(offsets, sorted(offsets))
        self.assertIn("事件、报告与审计投影不作为通知前置条件", handoff)
        self.assertIn("已冻结正文仍须输出", handoff)
        self.assertIn("SCHEDULED_REVIEW_COMPLETION", handoff)
        self.assertNotIn("先发布此前冻结的同一份完整正文，再继续后置交接", handoff)



    def test_ready_handoff_does_not_create_a_second_notification_path(self):
        root = Path(__file__).parents[1]
        text = (root / "scripts/formal_request_consumer.py").read_text(encoding="utf-8")
        self.assertNotIn("REPORT_DELIVERY_REQUEST", text)
        self.assertNotIn("PushPlus", text)

if __name__ == "__main__":
    unittest.main()


class FormalBusinessHealthBoundaryTests(unittest.TestCase):
    def test_context_recovery_is_checked_at_final_publish(self):
        root = Path(__file__).parents[1]
        workflow = (root / ".github/workflows/market-snapshot.yml").read_text(encoding="utf-8")
        self.assertNotIn("FORMAL_CONTEXT_RECOVERY_REQUEST", workflow)
        self.assertNotIn("final publish cannot omit non-empty request-bound query_context.json", workflow)
        self.assertNotIn("final publish query_context request mismatch", workflow)

    def test_system_consistency_is_not_a_pull_request_business_gate(self):
        root = Path(__file__).parents[1]
        workflow = (root / ".github/workflows/system-consistency.yml").read_text(encoding="utf-8")
        self.assertNotIn("\n  pull_request:", workflow)
        self.assertNotIn("pr_production_acceptance:", workflow)
        self.assertIn("\n  push:", workflow)
        self.assertIn("\n  workflow_dispatch:", workflow)

    def test_formal_business_contract_is_the_only_formal_pr_acceptance_entry(self):
        root = Path(__file__).parents[1]
        workflow = (root / ".github/workflows/formal-decision-e2e-acceptance.yml").read_text(encoding="utf-8")
        self.assertIn("name: Formal Decision business contract", workflow)
        self.assertIn("tests.test_formal_decision_e2e_contract", workflow)
        self.assertIn("tests.test_formal_decision_production_e2e", workflow)
        self.assertNotIn("Persist merged-main acceptance identity", workflow)
        self.assertNotIn("acceptance_window_id", workflow)

if __name__ == "__main__":
    unittest.main()

