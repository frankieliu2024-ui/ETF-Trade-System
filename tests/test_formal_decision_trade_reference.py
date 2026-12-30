import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import process_state_sync_request as sync


class FormalDecisionTradeReferenceTests(unittest.TestCase):
    def _root_with_completion(self, content):
        root = Path(tempfile.mkdtemp())
        directory = root / "requests/live_snapshot"
        directory.mkdir(parents=True)
        (directory / "formal-20261203-142909__scheduled_review_completion.json").write_text(
            json.dumps({
                "request_id": "formal-20261203-142909",
                "task_name": "ETF正式决策",
                "report_type": "ETF_FORMAL_DECISION",
                "requested_at_beijing": "2026-12-03T14:29:09+08:00",
                "final_content": content,
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        return root

    def test_formal_decision_reference_links_exit_completion(self):
        root = self._root_with_completion(
            "【ETF正式决策】2026-12-03 14:29 超时判断\n"
            "香港消费ETF鹏华（159265）建议部分降低风险。"
        )
        trade = {
            "formal_decision_reference": "【ETF正式决策】2026-12-03 14:29 超时判断",
            "code": "159265",
            "side": "SELL",
        }
        with patch.object(sync, "ROOT", root):
            self.assertEqual(
                sync.resolve_trade_linked_decision_id(trade),
                "FORMAL_COMPLETION:formal-20261203-142909",
            )

    def test_unresolved_reference_does_not_fall_back_to_old_decision(self):
        trade = {
            "formal_decision_reference": "【ETF正式决策】2026-12-03 14:29 超时判断",
            "code": "159265",
            "side": "SELL",
        }
        with patch.object(sync, "ROOT", Path(tempfile.mkdtemp())):
            self.assertEqual(
                sync.resolve_trade_linked_decision_id(
                    trade,
                    existing_linked_decision_id="FORMAL-20260929-090323__decision_090727",
                ),
                "",
            )


if __name__ == "__main__":
    unittest.main()


class BusinessHeadingCorrectionTests(unittest.TestCase):
    def test_different_title_and_identity_time_use_actual_pit_and_unique_action(self):
        from scripts.decision_trade_link import explicit_formal_completion
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d = root / "requests/live_snapshot"
            d.mkdir(parents=True)
            p = d / "formal-20261230-085754__scheduled_review_completion.json"
            body = {"task_name": "ETF正式决策", "report_type": "ETF_FORMAL_DECISION",
                    "market_date": "2026-12-29", "final_content": "【ETF正式决策】2026-12-29 08:57 正式判断\n【最终管理动作】\n1. ETF（511270）：新建Trial，5,000元。\n2. ETF（563900）：继续持有，不追加。"}
            p.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
            trade = {"decision_reference": "【ETF正式决策】2026-12-29 08:57正式判断",
                     "code": "511270", "side": "BUY", "executed_at_beijing": "2026-12-30T09:38:21+08:00"}
            wanted = "FORMAL_COMPLETION:formal-20261230-085754"
            with patch.object(sync, "ROOT", root):
                self.assertEqual(sync.resolve_trade_linked_decision_id(trade), wanted)
                self.assertEqual(sync.resolve_trade_linked_decision_id(trade | {"code": "563900"}), "")
                self.assertEqual(sync.resolve_trade_linked_decision_id(trade | {"executed_at_beijing":"2026-12-30T08:52:00+08:00"}), "")
                self.assertEqual(explicit_formal_completion(root, trade, wanted)[0], wanted)
                (d / "formal-20261229-085754__scheduled_review_completion.json").write_text(json.dumps(body), encoding="utf-8")
                self.assertEqual(sync.resolve_trade_linked_decision_id(trade), "")
