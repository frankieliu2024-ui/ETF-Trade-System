from pathlib import Path
import re
import unittest


class CaseArchiveFormatContractTest(unittest.TestCase):
    def test_case_archive_has_real_headings_and_no_escaped_newline_blocks(self):
        path = Path(__file__).parents[1] / "ETF交易复盘与经验库_2026.md"
        text = path.read_text(encoding="utf-8")

        # A literal \\n sequence is not a Markdown line break.  It makes a
        # human-readable projection look populated while the consistency
        # parser cannot see the CASE heading.
        self.assertNotRegex(text, r"^### .*CASE-[^\n]*\\n", re.MULTILINE)

        headings = {
            line.split("：", 1)[0].strip()
            for line in text.splitlines()
            if line.startswith("### ") and "CASE-" in line
        }
        self.assertIn("### 2.1.1 CASE-2026-12-22-01", headings)


if __name__ == "__main__":
    unittest.main()
