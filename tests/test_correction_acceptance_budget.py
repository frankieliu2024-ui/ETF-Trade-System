import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class CorrectionAcceptanceBudgetTests(unittest.TestCase):
    def test_correction_wait_covers_consistency_runtime_and_queue_margin(self):
        account = (ROOT / ".github/workflows/account-fact-maintenance.yml").read_text()
        consistency = (ROOT / ".github/workflows/system-consistency.yml").read_text()
        correction = account.split("\n  trade-fact-correction:", 1)[1]
        outer = int(re.search(r"timeout-minutes:\s*(\d+)", correction).group(1))
        inner = int(re.search(r"timeout-minutes:\s*(\d+)", consistency).group(1))
        attempts = int(re.search(r"for attempt in \$\(seq 1 (\d+)\); do", correction.split("gh workflow run system-consistency.yml", 1)[1]).group(1))
        sleep = int(re.search(r"sleep (\d+)", correction.split("gh workflow run system-consistency.yml", 1)[1]).group(1))
        wait = attempts * sleep
        self.assertGreaterEqual(wait, (inner + 5) * 60)
        self.assertGreaterEqual(outer * 60, wait + 5 * 60)
        self.assertIn('report.get("hard_error_count") != 0', correction)
        self.assertIn('acceptance.get("published_commit") != sys.argv[3]', correction)


if __name__ == "__main__":
    unittest.main()
