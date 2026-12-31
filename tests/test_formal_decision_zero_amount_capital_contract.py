from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MASTER = ROOT / "ETF规则_MASTER.md"
FORMAL = ROOT / "docs" / "Formal Decision执行与用户回复协议.md"


class FormalDecisionZeroAmountCapitalContractTests(unittest.TestCase):
    def test_master_already_requires_four_zero_amount_decision_elements(self):
        master = MASTER.read_text(encoding="utf-8")
        for phrase in (
            "当前最接近可执行的候选",
            "仍缺少的决定性证据",
            "最可能替代的当前资本用途",
            "最近复核节点",
            "现金仍是下一单位资本的最有效用途",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, master)

    def test_formal_protocol_explains_zero_without_forcing_a_candidate(self):
        formal = FORMAL.read_text(encoding="utf-8")
        for phrase in (
            "0元决策的资本竞争完整性要求", "正文不强行指定唯一“最近可执行候选”",
            "未取得的证据不是反证", "最近改变条件", "风险许可禁止新增时仍须完成候选比较",
            "旧仓卖出与新机会买入分别决议",
        ):
            self.assertIn(phrase, formal)

    def test_candidate_identity_and_trade_authority_are_preserved(self):
        formal = FORMAL.read_text(encoding="utf-8")
        self.assertIn("不把未形成动作等同禁买", formal)
        self.assertIn("旧仓卖出与新机会买入分别决议", formal)
        self.assertIn("不得为了买入候选而倒推旧仓卖出", formal)
        self.assertIn("不新增评分、机械排名、交易状态、金额档、风险许可、卖出标准或交易权限", formal)

    def test_contract_does_not_create_a_new_output_section_or_bds_dependency(self):
        formal = FORMAL.read_text(encoding="utf-8")
        self.assertNotIn("## 0元决策的资本竞争完整性要求", formal)
        self.assertIn("不新增输出章节、机会身份或交易节点", formal)
        self.assertIn("不新增输出章节、机会身份或交易节点", formal)
        self.assertIn("历史 BDS、旧完成记录", formal)
        # Formal Decision must continue to use its existing execution contract,
        # not the retired BDS business-decision chain.
        self.assertIn("不得创建、读取或依赖 BDS", formal)


if __name__ == "__main__":
    unittest.main()
