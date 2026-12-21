import json
from pathlib import Path

import unittest

from scripts.scheduled_review_completion_owner import validate_system_review_runtime_closure


def _write(root: Path, relative: str, value: dict) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(value), encoding="utf-8")


class RuntimeClosureTests(unittest.TestCase):
  def test_system_review_runtime_closure_rejects_stale_consistency_pointer(self):
    tmp_path = Path(self._tmpdir.name)
    import scripts.scheduled_review_completion_owner as owner
    owner.ROOT = tmp_path
    _write(tmp_path, "data/state/system_consistency.json", {
        "repository": {"github_run_id": "new-run", "head_sha": "new-sha"},
    })
    _write(tmp_path, "data/state/maintenance_health.json", {"status": "PASS"})
    _write(tmp_path, "data/state/self_healing_status.json", {"classification": "HEALTHY"})
    payload = {
        "report_type": "ETF_SYSTEM_REVIEW",
        "system_review": {
            "audit": {
                "consistency_run_id": "old-run",
                "consistency_sha": "new-sha",
                "maintenance_guard": "FAIL",
                "status": "completed",
            }
        },
    }
    with self.assertRaisesRegex(RuntimeError, "older consistency run"):
        validate_system_review_runtime_closure(payload)


  def test_system_review_runtime_closure_accepts_same_final_batch(self):
    tmp_path = Path(self._tmpdir.name)
    import scripts.scheduled_review_completion_owner as owner
    owner.ROOT = tmp_path
    _write(tmp_path, "data/state/system_consistency.json", {
        "repository": {"github_run_id": "same-run", "head_sha": "same-sha"},
    })
    _write(tmp_path, "data/state/maintenance_health.json", {"status": "PASS"})
    _write(tmp_path, "data/state/self_healing_status.json", {"classification": "HEALTHY"})
    validate_system_review_runtime_closure({
        "report_type": "ETF_SYSTEM_REVIEW",
        "system_review": {
            "audit": {
                "consistency_run_id": "same-run",
                "consistency_sha": "same-sha",
                "maintenance_guard": "PASS",
                "status": "completed",
            }
        },
    })

  def setUp(self):
    import tempfile
    self._tmpdir = tempfile.TemporaryDirectory()

  def tearDown(self):
    self._tmpdir.cleanup()


if __name__ == "__main__":
    unittest.main()
