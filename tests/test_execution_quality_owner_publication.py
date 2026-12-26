import json
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest

from scripts.build_execution_quality import projection_digest


ROOT = Path(__file__).resolve().parents[1]


class ExecutionQualityOwnerPublication(unittest.TestCase):
    def test_existing_owner_publishes_only_projection_and_semantic_replay_is_noop(self):
        workflow = (ROOT / ".github/workflows/account-fact-maintenance.yml").read_text()
        job = workflow.split("\n  execution-quality-only:\n", 1)[1]
        self.assertIn("github.ref == 'refs/heads/main'", job)
        self.assertIn("inputs.execution_quality_only", job)
        self.assertIn("!inputs.execution_quality_only", workflow.split("\n  execution-quality-only:", 1)[0])
        self.assertIn("group: etf-main-state-writer", workflow)
        shell = textwrap.dedent(job.split("        run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare = root / "remote.git"
            repo = root / "work"
            repo.mkdir()
            subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

            git("init", "-q", "-b", "main")
            git("config", "user.name", "fixture")
            git("config", "user.email", "fixture@example.invalid")
            git("remote", "add", "origin", str(bare))
            (repo / "data/state").mkdir(parents=True)
            (repo / "scripts").mkdir()
            account = repo / "data/state/account_fact.json"
            account.write_text('{"test":"immutable"}')
            path = repo / "data/state/execution_quality.json"
            path.write_text(json.dumps({"mode": "DECISION_EXECUTION_ATTRIBUTION", "trade_event_count": 0, "items": []}))
            (repo / "scripts/build_execution_quality.py").write_text(
                f"import sys\nsys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
                "from build_execution_quality import main\nmain()\n"
            )
            git("add", ".")
            git("commit", "-qm", "fixture")
            git("push", "-q", "origin", "HEAD:main")
            env = {**os.environ, "RUNNER_TEMP": tmp, "GITHUB_STEP_SUMMARY": str(root / "summary.txt"),
                   "ETF_SYSTEM_ROOT": str(repo), "REQUEST_INPUT": "", "PYTHONDONTWRITEBYTECODE": "1"}

            def run(**changes):
                return subprocess.run(["bash", "-c", shell], cwd=repo, env={**env, **changes},
                                      capture_output=True, text=True)

            blocked = run(REQUEST_INPUT="requests/account_sync/example.json")
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("Do not supply", blocked.stderr)
            first = run()
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            self.assertEqual(git("diff", "--name-only", "HEAD^", "HEAD"), "data/state/execution_quality.json")
            self.assertEqual(account.read_text(), '{"test":"immutable"}')
            self.assertIn("semantic_digest=", first.stdout)
            commit = git("rev-parse", "HEAD")
            published_digest = projection_digest(path, require_current_cohorts=True)
            second = run()
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertEqual(git("rev-parse", "HEAD"), commit)
            self.assertEqual(projection_digest(path, require_current_cohorts=True), published_digest)


if __name__ == "__main__":
    unittest.main()
