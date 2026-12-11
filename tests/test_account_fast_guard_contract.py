from pathlib import Path
import unittest


class AccountFastGuardContractTests(unittest.TestCase):
    def test_account_workflow_uses_account_fast_guard_scope(self):
        workflow = Path(".github/workflows/account-fact-maintenance.yml").read_text(encoding="utf-8")
        self.assertIn("python scripts/maintenance_guard.py --scope account-fast", workflow)

    def test_account_fast_scope_does_not_gate_on_derived_context_or_global_health(self):
        source = Path("scripts/maintenance_guard.py").read_text(encoding="utf-8")
        self.assertIn('parser.add_argument("--scope", choices=("full", "account-fast"), default="full")', source)
        self.assertIn('if account_fast_scope:', source)
        self.assertIn('overall_ok = rec["status"] == "PASS"', source)
        self.assertIn('"global_health_status": "NOT_EVALUATED" if account_fast_scope', source)

    def test_account_workflow_requires_published_trade_events_and_guard_success(self):
        workflow = Path(".github/workflows/account-fact-maintenance.yml").read_text(encoding="utf-8")
        self.assertIn('events/trades/{event_id}.json', workflow)
        self.assertIn("steps.maintenance_guard.outcome != 'success'", workflow)
        self.assertNotIn("id: commit_derived\n        continue-on-error: true", workflow)
        self.assertIn("if: always() && (steps.commit_derived.outcome == 'success' || steps.commit_derived.outcome == 'failure')", workflow)

    def test_global_consistency_skips_account_intermediate_publish(self):
        workflow = Path(".github/workflows/system-consistency.yml").read_text(encoding="utf-8")
        self.assertIn("chore: publish canonical account fact immediately", workflow)
        self.assertIn("Skipping global acceptance for canonical account intermediate publish", workflow)

    def test_lifecycle_resolution_reuses_single_execution_projection(self):
        source = Path("scripts/lifecycle_state.py").read_text(encoding="utf-8")
        self.assertIn("executions: list[dict[str, Any]] | None = None", source)
        self.assertIn("executions = executions if executions is not None else _executions(root)", source)
        self.assertIn("_resolution(root, decision_with_due, as_of, executions)", source)

    def test_account_fact_refresh_defers_dashboard_until_final_projection(self):
        source = Path("scripts/process_state_sync_request.py").read_text(encoding="utf-8")
        formal = Path("scripts/sync_formal_files.py").read_text(encoding="utf-8")
        self.assertIn("defer_dashboard=request_type == \\"ACCOUNT_FACT_REFRESH\\"", source)
        self.assertIn("dashboard_deferred", formal)


if __name__ == "__main__":
    unittest.main()
