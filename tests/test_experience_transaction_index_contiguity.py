import unittest
from pathlib import Path

from scripts.formal_document_structure import (
    is_transaction_index_row,
    normalize_transaction_index_notes,
)

ROOT = Path(__file__).resolve().parents[1]


class TransactionIndexContinuityTests(unittest.TestCase):
    def test_interleaved_audit_note_is_preserved_after_rows(self):
        original = (
            "|日期时间|标的|\n|-|-|\n"
            "|2026-12-30 09:38:21|旧成交|\n"
            "- 已废止汇总凭证，保留审计说明。\n"
            "|2026-12-31 14:38:49|新成交|\n\n"
        )
        result = normalize_transaction_index_notes(original)
        lines = result.splitlines()
        positions = [i for i, line in enumerate(lines) if is_transaction_index_row(line)]
        self.assertEqual(positions, list(range(positions[0], positions[-1] + 1)))
        self.assertGreater(lines.index("- 已废止汇总凭证，保留审计说明。"), positions[-1])
        self.assertEqual(normalize_transaction_index_notes(result), result)
        self.assertEqual(result.count("已废止汇总凭证"), 1)

    def test_contiguous_index_is_unchanged(self):
        table = "|2026-12-30|甲|\n|2026-12-31|乙|\n\n- 审计说明\n"
        self.assertEqual(normalize_transaction_index_notes(table), table)

    def test_unexpected_structure_is_not_silently_moved(self):
        table = "|2026-12-30|甲|\n### 其他章节\n|2026-12-31|乙|\n"
        with self.assertRaises(ValueError):
            normalize_transaction_index_notes(table)

    def test_correction_owner_publishes_experience_projection(self):
        workflow = (ROOT / ".github/workflows/account-fact-maintenance.yml").read_text()
        correction = workflow.split("\n  trade-fact-correction:", 1)[1]
        self.assertIn("sync_experience_transaction_index(event)", correction)
        add = next(line for line in correction.splitlines() if "git add --" in line)
        self.assertIn("ETF交易复盘与经验库_2026.md", add)


if __name__ == "__main__":
    unittest.main()
