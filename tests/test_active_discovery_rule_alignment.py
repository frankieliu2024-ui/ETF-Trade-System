"""Audit the existing rules, source routing and exact task readback, not task runtime."""
import hashlib
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ActiveDiscoveryRuleAlignmentTests(unittest.TestCase):
    def read(self, path):
        return (ROOT / path).read_text(encoding="utf-8")

    def test_rule_scope_and_routing(self):
        index = self.read("ETF_SYSTEM_INDEX.md")
        master = self.read("ETF规则_MASTER.md")
        discovery = self.read("docs/ETF Discovery运行协议.md")
        for path in ("docs/ETF%20Discovery运行协议.md",
                     "data/state/formal_discovery_current.json",
                     "data/market/discovery_history/YYYY-MM-DD.json",
                     "data/state/formal_opportunity_current.json"):
            self.assertIn(path, index)
        self.assertIn("12只是持续监测与完整评估的资源保护上限，不是Discovery候选上限", master)
        self.assertIn("不以账户资金、最小交易单位、交易金额", master)
        self.assertIn("不反向压制研究", master)
        self.assertIn("每个正式交接候选默认进入主动买入决策", master)
        self.assertIn("合格主表达默认Trial", master)
        self.assertIn("Discovery生产者不再使用交易资格式等级、默认BUY", discovery)
        self.assertIn("候选默认进入主动买入决策", discovery)
        self.assertIn("正式报价可用性分别披露", discovery)
        self.assertIn("完整SHA256观测池无损物理编码", discovery)

    def test_current_prompt_and_schedule_readback_registry_match(self):
        pointer = json.loads(self.read("docs/freezes/ETF_THREE_TASKS_CURRENT_FREEZE.json"))
        registry = json.loads(self.read("docs/freezes/archive/registries/ETF三类任务冻结注册表.json"))
        self.assertEqual(pointer["authority"], "CHATGPT_SCHEDULED_TASK_LIVE_PROMPT")
        self.assertNotEqual(pointer["freeze_status"], "SEALED")
        left = {x["automation_id"]: x for x in pointer["tasks"]}
        right = {x["automation_id"]: x for x in registry["tasks"]}
        self.assertEqual(set(left), set(right))
        self.assertEqual(len(left), 3)
        def blob(v):
            return hashlib.sha1(b"blob " + str(len(v)).encode() + b"\x00" + v).hexdigest()
        for key, x in left.items():
            y = right[key]
            for field in ("prompt_snapshot_path", "prompt_git_blob_sha", "schedule_snapshot_path", "schedule_git_blob_sha", "automation_record_updated_at_utc"):
                self.assertEqual(x[field], y[field], (key, field))
            for field in ("prompt", "schedule"):
                data = (ROOT / x[f"{field}_snapshot_path"]).read_bytes()
                self.assertEqual(blob(data), x[f"{field}_git_blob_sha"])
                self.assertTrue((ROOT / x[f"previous_{field}_snapshot_path"]).is_file())
            self.assertEqual((ROOT / x["schedule_snapshot_path"]).read_bytes(),
                             (ROOT / x["previous_schedule_snapshot_path"]).read_bytes())
            self.assertEqual(x["platform_native_hash_status"], "NOT_EXPOSED_BY_UI")
        formal = next(x for x in left.values() if x["task_id"] == "ETF正式决策")
        prompt = self.read(formal["prompt_snapshot_path"])
        for text in ("Discovery候选默认进入主动买入决策。正式决策必须逐只读取", "T+5/T+10历史相似样本及其成熟结果",
                     "默认形成5,000元Trial", "只有逐只复核组内对象后", "最小单位超额不得突破金额档"):
            self.assertIn(text, prompt)
        self.assertIn("当前回读入口", self.read("docs/Formal Decision重构版任务指令.md"))


if __name__ == "__main__":
    unittest.main()
