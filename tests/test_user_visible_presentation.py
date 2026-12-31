from __future__ import annotations

import unittest

from scripts.user_visible_presentation import (
    _formal_object_numbering_errors,
    build_formal_decision_presentation_binding,
    validate_formal_decision_reply_nonblocking,
    validate_user_visible_content,
    formal_decision_semantic_errors,
)


SECURITIES = {
    "159981": "能源化工ETF",
    "561980": "半导体设备ETF",
    "159992": "创新药ETF",
}


class UserVisiblePresentationContractTests(unittest.TestCase):
    def test_rejects_bare_known_security_code(self):
        with self.assertRaisesRegex(ValueError, "创新药ETF"):
            validate_user_visible_content("159992已成交。", security_map=SECURITIES)

    def test_rejects_slash_joined_bare_codes(self):
        with self.assertRaisesRegex(ValueError, "能源化工ETF"):
            validate_user_visible_content("159981/561980仍有历史归因。", security_map=SECURITIES)

    def test_accepts_canonical_security_display_identity(self):
        validate_user_visible_content(
            "能源化工ETF（159981）/半导体设备ETF（561980）仍有历史归因；创新药ETF（159992）已进入持仓。",
            security_map=SECURITIES,
        )

    def test_rejects_closure_before_canonical_acceptance(self):
        with self.assertRaisesRegex(ValueError, "canonical persistence"):
            validate_user_visible_content("【执行状态】本事项已闭环", security_map=SECURITIES)

    def test_accepts_closure_only_when_explicitly_confirmed(self):
        validate_user_visible_content(
            "【执行状态】本事项已闭环\n\n本事项结束，不再追加维护。",
            security_map=SECURITIES,
            canonical_closure_confirmed=True,
        )

    def test_rejects_internal_identity_in_normal_business_mode(self):
        with self.assertRaisesRegex(ValueError, "internal identity"):
            validate_user_visible_content("request_id=abc123", security_map=SECURITIES)

    def test_allows_internal_identity_in_explicit_technical_audit_mode(self):
        validate_user_visible_content(
            "request_id=abc123；commit SHA=deadbeef",
            security_map=SECURITIES,
            technical_audit_mode=True,
        )

    def test_does_not_reject_unrelated_six_digit_values(self):
        validate_user_visible_content(
            "本次样本编号123456，金额123456元；数据日期2026-09-29。",
            security_map=SECURITIES,
        )



    def test_rejects_evidenced_control_plane_jargon_in_normal_business_mode(self):
        samples = (
            "本次 request-bound 正式事实已经 READY，Discovery 亦 READY，没有动作级 blocker。",
            "持仓ETF追加全部为 NO_ADD。",
            "BUSINESS_DECISION_READY，reply_freezable=true。",
            "canonical persistence 尚在后续处理。",
            "Observation EXIT。",
        )
        for sample in samples:
            with self.subTest(sample=sample):
                with self.assertRaisesRegex(ValueError, "business language"):
                    validate_user_visible_content(sample, security_map=SECURITIES)

    def test_accepts_plain_business_equivalents(self):
        samples = (
            "本次判断所需的账户、行情和全市场机会数据均已满足决策要求，目前没有影响判断的关键数据缺口。",
            "现有ETF持仓本次均不建议追加资金。",
            "本次判断已经形成，但相关正式状态更新尚未全部确认。",
            "本次判断认为应移出观察范围。",
            "最新行情截至13:05，满足本次判断的时效要求。",
        )
        for sample in samples:
            with self.subTest(sample=sample):
                validate_user_visible_content(sample, security_map=SECURITIES)

    def test_allows_control_plane_jargon_in_explicit_technical_audit_mode(self):
        validate_user_visible_content(
            "request-bound READY；Discovery READY；NO_ADD；Observation EXIT；canonical persistence",
            security_map=SECURITIES,
            technical_audit_mode=True,
        )

    def test_formal_reply_presentation_failure_never_revokes_business_ready(self):
        result = validate_formal_decision_reply_nonblocking(
            "159992已成交。",
            security_map=SECURITIES,
        )
        self.assertTrue(result["business_reply_eligible"])
        self.assertFalse(result["presentation_valid"])
        self.assertIn("创新药ETF", result["presentation_error"])

    def test_formal_reply_closure_tense_failure_never_revokes_business_ready(self):
        result = validate_formal_decision_reply_nonblocking(
            "【执行状态】本事项已闭环",
            security_map=SECURITIES,
            canonical_closure_confirmed=False,
        )
        self.assertTrue(result["business_reply_eligible"])
        self.assertFalse(result["presentation_valid"])

    def test_formal_reply_valid_payload_remains_immediately_eligible(self):
        result = validate_formal_decision_reply_nonblocking(
            "创新药ETF（159992）继续持有。",
            security_map=SECURITIES,
        )
        self.assertEqual(
            result,
            {
                "business_reply_eligible": True,
                "presentation_valid": True,
                "presentation_error": "",
            },
        )

    def test_formal_decision_binding_fingerprints_checked_text(self):
        binding = build_formal_decision_presentation_binding(
            "【业务结论】保持现金。",
            request_id="formal-test-request",
            decision_id="formal-test-decision",
        )
        self.assertTrue(binding["presentation_valid"])
        self.assertEqual(binding["request_id"], "formal-test-request")
        self.assertEqual(binding["decision_id"], "formal-test-decision")
        self.assertEqual(len(binding["content_sha256"]), 64)

    def test_formal_decision_binding_preserves_business_eligibility_on_noise(self):
        binding = build_formal_decision_presentation_binding(
            "READY：request_id=internal",
            request_id="formal-test-request",
            decision_id="formal-test-decision",
        )
        self.assertTrue(binding["business_reply_eligible"])
        self.assertFalse(binding["presentation_valid"])


    def test_accepts_explicit_zero_opportunity_count_without_fake_object_numbering(self):
        content = (
            "【机会ETF逐只评估】\n"
            "本次正式机会对象为0只，未形成机会对象。"
        )
        self.assertEqual(_formal_object_numbering_errors(content), [])

    def test_accepts_current_primary_object_and_nested_secondary_numbering(self):
        content = (
            "【ETF正式决策】2026-11-02 10:00 正式判断\n\n"
            "【全市场发现逐只评估】\n\n"
            "1. 候选甲（159001）：\n\n"
            "（1）仅为发现输入。\n\n"
            "【执行状态】\n\n"
            "本次仅形成管理建议，无交易。"
        )
        self.assertEqual(_formal_object_numbering_errors(content), [])

    def test_rejects_technical_handoff_heading_in_business_body(self):
        with self.assertRaisesRegex(ValueError, "technical handoff state"):
            validate_user_visible_content(
                "【ETF正式决策】2026-11-02 10:00 正式判断\n\n【后置交接状态】\n\n技术状态。",
                security_map=SECURITIES,
            )

    def test_discovery_and_observation_can_be_grouped_without_fake_numbering(self):
        content = (
            "【ETF正式决策】2026-12-31 14:30 正式判断\n\n"
            "【全市场发现】\n\n科技组以主表达参与资本比较，其他对象共享收益驱动。\n\n"
            "【观察ETF】\n\n观察身份不变。\n\n"
            "【机会ETF】\n\n已形成的机会按动作及金额另行说明。"
        )
        self.assertEqual(_formal_object_numbering_errors(content), [])

    def test_single_discovery_entry_does_not_require_nested_numbering(self):
        content = (
            "【ETF正式决策】2026-12-31 14:30 正式判断\n\n"
            "【全市场发现逐只评估】\n\n"
            "1. 科技组：比较主表达和反向证据。"
        )
        self.assertEqual(_formal_object_numbering_errors(content), [])

    def test_rejects_out_of_order_holding_numbering(self):
        content = (
            "【ETF正式决策】2026-12-31 14:30 正式判断\n\n"
            "【全部实际持仓】\n\n2. 持仓甲：继续持有。"
        )
        self.assertTrue(_formal_object_numbering_errors(content))

    def test_zero_deployment_needs_no_forced_nearest_candidate_or_partial_sell(self):
        content = (
            "【ETF正式决策】2026-12-31 14:30 正式判断\n\n"
            "【风险与市场状态】\n风险许可允许Trial。\n\n"
            "【全市场机会与资本竞争】\n现金与持仓和机会比较，现金是下一单位资本的胜出用途，"
            "原因是迁移成本和共同风险。建议新增部署0元。\n\n"
            "【机会ETF】\n未形成机会对象，Trial和Confirm均为0元。\n\n"
            "【全部实际持仓】\n能源ETF（159981）：继续持有，继续占资优于现金和替代机会；"
            "因为失败风险和迁移成本可控，保留右尾及账户功能。若从零进入，愿意配置。追加不追加。"
        )
        errors = formal_decision_semantic_errors(content)
        self.assertFalse(any("nearest_candidate" in e or "missing_reduce" in e for e in errors), errors)

    def test_positive_opportunity_does_not_require_zero_deployment(self):
        content = (
            "【ETF正式决策】2026-12-31 14:30 正式判断\n\n"
            "【机会ETF】\n1. 能源ETF（159981）：建议Trial 5,000元，资金来源为现金，失效则取消。"
        )
        errors = formal_decision_semantic_errors(content)
        self.assertFalse(any(e.startswith("formal_presentation_opportunity_") for e in errors), errors)

    def test_rejects_global_primary_numbering_across_sections(self):
        content = "【第一节】\n\n1. 第一项\n\n【第二节】\n\n2. 第二项\n\n【第三节】\n\n3. 第三项"
        with self.assertRaisesRegex(ValueError, "numbering must restart"):
            validate_user_visible_content(content, security_map=SECURITIES)

    def test_rejects_missing_numbering_space(self):
        with self.assertRaisesRegex(ValueError, "requires a space"):
            validate_user_visible_content("【结论】\n\n1.结论", security_map=SECURITIES)

    def test_rejects_verbose_beijing_time_statement(self):
        content = "【复核时点（北京时间）】\n\n本次判断时间为北京时间2026-10-17 10:55，系统时钟记录为10:55:35（UTC+08:00），并按照执行环境和启动后事实边界完成多层转换与核对。"
        with self.assertRaisesRegex(ValueError, "too verbose"):
            validate_user_visible_content(content, security_map=SECURITIES)

    def test_rejects_internal_execution_terms(self):
        with self.assertRaisesRegex(ValueError, "internal execution term"):
            validate_user_visible_content("【状态】\n\nworkflow已完成，PushPlus已发送。", security_map=SECURITIES)

if __name__ == "__main__":
    unittest.main()
