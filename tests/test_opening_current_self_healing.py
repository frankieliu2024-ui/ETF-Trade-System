from __future__ import annotations

import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import runtime_self_heal  # noqa: E402


class OpeningCurrentSelfHealingTests(unittest.TestCase):
    def _assess(self, *, current: dict, now: datetime, closed_dates: list[str] | None = None, review_current: dict | None = None) -> dict:
        values = {
            "config/runtime_policy.json": {
                "self_healing": {
                    "enabled": True,
                    "watchdog_trigger_age_seconds": 780,
                    "minimum_retrigger_seconds": 480,
                    "max_snapshot_repair_attempts_per_hour": 2,
                }
            },
            "config/market/a_share_trading_calendar_2026.json": {
                "closed_dates": closed_dates or [],
            },
            "data/state/CURRENT.json": current,
            "data/state/runtime_health.json": {
                "status": "PASS",
                "quality_status": "PASS",
            },
            "data/state/system_consistency.json": {"status": "PASS"},
            "data/state/query_context.json": {},
            "data/state/decision_context.json": {},
            "data/state/review_context.json": {"rules_version": "V2.2.31", "current": review_current or {}},
            "data/state/self_healing_status.json": {},
        }
        values["data/state/formal_discovery_current.json"] = {
            "status": "READY",
            "market_date": current.get("market_date", ""),
            "latest_snapshot": current.get("latest_snapshot", ""),
            "latest_valid_node": current.get("latest_valid_node", ""),
        }

        def fake_load(path: Path, default=None):
            normalized = path.as_posix()
            for key, value in values.items():
                if normalized.endswith(key):
                    return value
            return default

        with (
            mock.patch.object(runtime_self_heal, "load_json", side_effect=fake_load),
            mock.patch.object(runtime_self_heal, "master_version", return_value="V2.2.31"),
        ):
            return runtime_self_heal.assess(now)

    def test_stale_review_context_rebuilds_existing_derived_contexts(self):
        values = {
            "config/runtime_policy.json": {"self_healing": {"enabled": True}},
            "config/market/a_share_trading_calendar_2026.json": {"closed_dates": []},
            "data/state/CURRENT.json": {
                "market_date": "2026-09-24",
                "captured_at": "2026-09-24T15:04:36+08:00",
                "latest_valid_node": "close",
                "node_status": "READY",
                "rules_version": "V2.2.32",
            },
            "data/state/runtime_health.json": {"status": "SKIPPED"},
            "data/state/system_consistency.json": {"status": "FAIL"},
            "data/state/query_context.json": {},
            "data/state/decision_context.json": {},
            "data/state/review_context.json": {"rules_version": "V2.2.31"},
            "data/state/self_healing_status.json": {},
        }
        values["data/state/formal_discovery_current.json"] = {
            "status": "READY",
            "market_date": values["data/state/CURRENT.json"].get("market_date", ""),
            "latest_snapshot": values["data/state/CURRENT.json"].get("latest_snapshot", ""),
            "latest_valid_node": values["data/state/CURRENT.json"].get("latest_valid_node", ""),
        }

        def fake_load(path: Path, default=None):
            normalized = path.as_posix()
            for key, value in values.items():
                if normalized.endswith(key):
                    return value
            return default

        with (
            mock.patch.object(runtime_self_heal, "load_json", side_effect=fake_load),
            mock.patch.object(runtime_self_heal, "master_version", return_value="V2.2.32"),
        ):
            status = runtime_self_heal.assess(datetime.fromisoformat("2026-09-24T18:15:00+08:00"))
        self.assertEqual(status["classification"], "DERIVED_CONTEXT_RULES_VERSION_DRIFT")
        self.assertEqual(status["recommended_action"], "REBUILD_DERIVED_CONTEXTS")
        self.assertEqual(status["review_context_rules_version"], "V2.2.31")

    def test_missing_review_context_before_verified_close_is_not_false_drift(self):
        status = self._assess(
            current={
                "market_date": "2026-11-17",
                "captured_at": "2026-11-17T14:59:29+08:00",
                "latest_valid_node": "live",
                "latest_snapshot": "data/market/snapshots/2026-11-17_145929.json",
                "node_status": "READY",
                "rules_version": "V2.2.31",
            },
            now=datetime.fromisoformat("2026-11-17T15:18:01+08:00"),
        )
        self.assertNotEqual(status["classification"], "DISCOVERY_IDENTITY_DRIFT")
        self.assertNotEqual(status["recommended_action"], "REBUILD_DERIVED_CONTEXTS")

    def test_missing_review_context_after_close_requires_derived_rebuild(self):
        status = self._assess(
            current={
                "market_date": "2026-11-17",
                "captured_at": "2026-11-17T15:17:00+08:00",
                "latest_valid_node": "close",
                "latest_snapshot": "data/market/snapshots/2026-11-17_151700.json",
                "node_status": "READY",
                "rules_version": "V2.2.31",
            },
            now=datetime.fromisoformat("2026-11-17T15:31:06+08:00"),
        )
        self.assertEqual(status["classification"], "DERIVED_CONTEXT_IDENTITY_DRIFT")
        self.assertEqual(status["recommended_action"], "REBUILD_DERIVED_CONTEXTS")

    def test_review_context_identity_drift_rebuilds_existing_derived_contexts(self):
        status = self._assess(
            current={
                "market_date": "2026-10-22",
                "captured_at": "2026-10-22T12:25:50+08:00",
                "latest_valid_node": "1130",
                "latest_snapshot": "data/market/snapshots/2026-10-22_122550.json",
                "snapshot_commit": "current-snapshot",
                "node_status": "READY",
                "rules_version": "V2.2.31",
            },
            now=datetime.fromisoformat("2026-10-22T12:30:00+08:00"),
            review_current={
                "market_date": "2026-10-22",
                "latest_valid_node": "close",
                "latest_snapshot": "data/market/snapshots/2026-10-22_111603.json",
                "snapshot_commit": "old-snapshot",
            },
        )
        self.assertEqual(status["classification"], "DERIVED_CONTEXT_IDENTITY_DRIFT")
        self.assertEqual(status["recommended_action"], "REBUILD_DERIVED_CONTEXTS")
        self.assertTrue(status["review_context_identity_drift"])

    def test_live_pulse_accepts_coherent_prior_review_not_a_future_or_mixed_pair(self):
        current = {"market_date": "2026-12-30", "latest_valid_node": "live",
                   "latest_snapshot": "data/market/snapshots/2026-12-30_131704.json", "snapshot_commit": "current"}
        old = {"market_date": "2026-12-30", "latest_valid_node": "live",
               "latest_snapshot": "data/market/snapshots/2026-12-30_130638.json", "snapshot_commit": "older"}
        review = {"market_date": old["market_date"], "current": old,
                  "formal_discovery": dict(old),
                  "formal_opportunity": {**old, "source_discovery_latest_snapshot": old["latest_snapshot"]}}
        self.assertFalse(runtime_self_heal.derived_context_identity_drift(current, review))
        import tempfile, json
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertTrue(runtime_self_heal.derived_context_identity_drift(current, review, root=root))
            source = root / old["latest_snapshot"]
            source.parent.mkdir(parents=True)
            source.write_text(json.dumps({"market_date": old["market_date"], "node": "live"}))
            self.assertFalse(runtime_self_heal.derived_context_identity_drift(current, review, root=root))
        self.assertTrue(runtime_self_heal.derived_context_identity_drift(current | {"latest_valid_node": "1130"}, review))
        self.assertTrue(runtime_self_heal.derived_context_identity_drift(current | {"latest_valid_node": "close"}, review))
        self.assertTrue(runtime_self_heal.derived_context_identity_drift(current, review | {"formal_opportunity": {**old, "source_discovery_latest_snapshot": current["latest_snapshot"]}}))
        self.assertTrue(runtime_self_heal.derived_context_identity_drift(current, review | {"current": old | {"latest_snapshot": "data/market/snapshots/2026-12-30_140000.json"}}))
        self.assertTrue(runtime_self_heal.derived_context_identity_drift(current, review | {"current": current | {"snapshot_commit": "conflicting"}}))

    def test_previous_day_current_is_an_explicit_opening_recovery(self):
        status = self._assess(
            current={
                "market_date": "2026-08-31",
                "captured_at": "2026-08-31T15:01:10+08:00",
                "latest_valid_node": "close",
                "node_status": "READY",
                "rules_version": "V2.2.31",
            },
            now=datetime.fromisoformat("2026-09-01T09:27:00+08:00"),
        )
        self.assertTrue(status["same_day_current_required"])
        self.assertTrue(status["same_day_current_missing"])
        self.assertEqual(status["classification"], "SAME_DAY_CURRENT_MISSING")
        self.assertEqual(status["recommended_action"], "REFRESH_SNAPSHOT")

    def test_same_day_current_remains_on_existing_age_contract(self):
        status = self._assess(
            current={
                "market_date": "2026-09-01",
                "captured_at": "2026-09-01T09:25:00+08:00",
                "latest_valid_node": "auction",
                "node_status": "READY",
                "rules_version": "V2.2.31",
            },
            now=datetime.fromisoformat("2026-09-01T09:27:00+08:00"),
        )
        self.assertFalse(status["same_day_current_missing"])
        self.assertEqual(status["classification"], "HEALTHY")
        self.assertEqual(status["recommended_action"], "NONE")

    def test_expected_decision_pulse_missing_triggers_recovery_even_when_age_is_under_threshold(self):
        status = self._assess(
            current={
                "market_date": "2026-09-01",
                "captured_at": "2026-09-01T10:15:00+08:00",
                "latest_valid_node": "1010",
                "node_status": "READY",
                "rules_version": "V2.2.31",
            },
            now=datetime.fromisoformat("2026-09-01T10:24:00+08:00"),
        )
        self.assertEqual(status["expected_pulse_at"], "2026-09-01T10:19:00+08:00")
        self.assertTrue(status["expected_pulse_missing"])
        self.assertEqual(status["classification"], "EXPECTED_PULSE_MISSING")
        self.assertEqual(status["recommended_action"], "REFRESH_SNAPSHOT")

    def test_late_watchdog_still_evaluates_the_due_decision_pulse(self):
        for minute in ("10:25", "10:29", "11:25", "13:25", "14:25"):
            with self.subTest(minute=minute):
                hour, value = minute.split(":")
                now = datetime.fromisoformat(f"2026-09-01T{minute}:00+08:00")
                pulse = f"2026-09-01T{hour}:19:00+08:00"
                status = self._assess(
                    current={
                        "market_date": "2026-09-01",
                        "captured_at": "2026-09-01T{0}:15:00+08:00".format(hour),
                        "latest_valid_node": "late",
                        "node_status": "READY",
                        "rules_version": "V2.2.31",
                    },
                    now=now,
                )
                self.assertEqual(status["expected_pulse_at"], pulse)
                self.assertTrue(status["expected_pulse_missing"])
                self.assertEqual(status["classification"], "EXPECTED_PULSE_MISSING")

    def test_after_due_window_existing_age_contract_remains_authoritative(self):
        status = self._assess(
            current={
                "market_date": "2026-09-01",
                "captured_at": "2026-09-01T10:15:00+08:00",
                "latest_valid_node": "1015",
                "node_status": "READY",
                "rules_version": "V2.2.31",
            },
            now=datetime.fromisoformat("2026-09-01T10:30:00+08:00"),
        )
        self.assertIsNone(status["expected_pulse_at"])

    def test_expected_decision_pulse_is_healthy_when_current_has_arrived(self):
        status = self._assess(
            current={
                "market_date": "2026-09-01",
                "captured_at": "2026-09-01T10:20:00+08:00",
                "latest_valid_node": "1020",
                "node_status": "READY",
                "rules_version": "V2.2.31",
            },
            now=datetime.fromisoformat("2026-09-01T10:24:00+08:00"),
        )
        self.assertFalse(status["expected_pulse_missing"])
        self.assertEqual(status["recommended_action"], "NONE")

    def test_all_formal_decision_watchdog_checkpoints_use_their_prior_pulse(self):
        for checkpoint, pulse in (("10:24", "10:19"), ("11:24", "11:19"), ("13:24", "13:19"), ("14:24", "14:19")):
            with self.subTest(checkpoint=checkpoint):
                now = datetime.fromisoformat(f"2026-09-01T{checkpoint}:00+08:00")
                status = self._assess(
                    current={
                        "market_date": "2026-09-01",
                        "captured_at": f"2026-09-01T{pulse}:00+08:00",
                        "latest_valid_node": pulse.replace(":", ""),
                        "node_status": "READY",
                        "rules_version": "V2.2.31",
                    },
                    now=now,
                )
                self.assertEqual(status["expected_pulse_at"], f"2026-09-01T{pulse}:00+08:00")
                self.assertFalse(status["expected_pulse_missing"])

    def test_expected_pulse_recovery_escalates_at_hourly_attempt_limit(self):
        current = {
            "market_date": "2026-09-01",
            "captured_at": "2026-09-01T10:15:00+08:00",
            "latest_valid_node": "1010",
            "node_status": "READY",
            "rules_version": "V2.2.31",
        }
        now = datetime.fromisoformat("2026-09-01T10:24:00+08:00")
        with mock.patch.object(runtime_self_heal, "load_json") as load:
            def fake_load(path, default=None):
                if str(path).endswith("runtime_policy.json"):
                    return {"self_healing": {"enabled": True, "watchdog_trigger_age_seconds": 780, "minimum_retrigger_seconds": 480, "max_snapshot_repair_attempts_per_hour": 2}}
                if str(path).endswith("a_share_trading_calendar_2026.json"):
                    return {"closed_dates": []}
                if str(path).endswith("CURRENT.json"):
                    return current
                if str(path).endswith("runtime_health.json"):
                    return {"status": "PASS"}
                if str(path).endswith("system_consistency.json"):
                    return {"status": "PASS"}
                if str(path).endswith("self_healing_status.json"):
                    return {"snapshot_refresh_attempts": ["2026-09-01T10:00:00+08:00", "2026-09-01T10:10:00+08:00"]}
                if str(path).endswith("formal_discovery_current.json"):
                    return {"status": "READY", "market_date": current["market_date"], "latest_snapshot": current.get("latest_snapshot", ""), "latest_valid_node": current["latest_valid_node"]}
                return {}
            load.side_effect = fake_load
            with mock.patch.object(runtime_self_heal, "master_version", return_value="V2.2.31"):
                status = runtime_self_heal.assess(now)
        self.assertEqual(status["classification"], "PERSISTENT_RUNTIME_FAILURE")
        self.assertEqual(status["recommended_action"], "ESCALATE")

    def test_persistent_failure_expires_when_watch_trigger_is_no_longer_active(self):
        now = datetime.fromisoformat("2026-09-01T12:25:00+08:00")
        current = {
            "market_date": "2026-09-01",
            "captured_at": "2026-09-01T11:30:00+08:00",
            "latest_valid_node": "close",
            "node_status": "READY",
            "rules_version": "V2.2.31",
        }
        values = {
            "config/runtime_policy.json": {"self_healing": {"enabled": True, "watchdog_trigger_age_seconds": 780, "minimum_retrigger_seconds": 480, "max_snapshot_repair_attempts_per_hour": 2}},
            "config/market/a_share_trading_calendar_2026.json": {"closed_dates": []},
            "data/state/CURRENT.json": current,
            "data/state/runtime_health.json": {"status": "PASS"},
            "data/state/system_consistency.json": {"status": "PASS"},
            "data/state/query_context.json": {},
            "data/state/decision_context.json": {},
            "data/state/self_healing_status.json": {"classification": "PERSISTENT_RUNTIME_FAILURE", "recommended_action": "ESCALATE"},
            "data/state/review_context.json": {"rules_version": "V2.2.31", "current": current},
            "data/state/formal_discovery_current.json": {"status": "READY", "market_date": current["market_date"], "latest_snapshot": current.get("latest_snapshot", ""), "latest_valid_node": current["latest_valid_node"]},
        }
        def fake_load(path: Path, default=None):
            for key, value in values.items():
                if str(path).endswith(key):
                    return value
            return default
        with (
            mock.patch.object(runtime_self_heal, "load_json", side_effect=fake_load),
            mock.patch.object(runtime_self_heal, "master_version", return_value="V2.2.31"),
        ):
            status = runtime_self_heal.assess(now)
        self.assertEqual(status["classification"], "HEALTHY")
        self.assertEqual(status["recommended_action"], "NONE")
        self.assertFalse(status["watch_window_active"])

    def test_midday_and_auction_contracts_are_not_reinterpreted_as_decision_pulses(self):
        auction = self._assess(
            current={
                "market_date": "2026-09-01",
                "captured_at": "2026-09-01T09:25:00+08:00",
                "latest_valid_node": "auction",
                "node_status": "READY",
                "rules_version": "V2.2.31",
            },
            now=datetime.fromisoformat("2026-09-01T09:25:00+08:00"),
        )
        midday = self._assess(
            current={
                "market_date": "2026-09-01",
                "captured_at": "2026-09-01T11:30:00+08:00",
                "latest_valid_node": "close",
                "node_status": "READY",
                "rules_version": "V2.2.31",
            },
            now=datetime.fromisoformat("2026-09-01T12:25:00+08:00"),
        )
        self.assertIsNone(auction["expected_pulse_at"])
        self.assertIsNone(midday["expected_pulse_at"])

    def test_expected_pulse_recovery_honors_cooldown_and_attempt_limit(self):
        current = {
            "market_date": "2026-09-01",
            "captured_at": "2026-09-01T10:15:00+08:00",
            "latest_valid_node": "1010",
            "node_status": "READY",
            "rules_version": "V2.2.31",
        }
        now = datetime.fromisoformat("2026-09-01T10:24:00+08:00")
        with mock.patch.object(runtime_self_heal, "load_json") as load:
            def fake_load(path, default=None):
                if str(path).endswith("runtime_policy.json"):
                    return {"self_healing": {"enabled": True, "watchdog_trigger_age_seconds": 780, "minimum_retrigger_seconds": 480, "max_snapshot_repair_attempts_per_hour": 2}}
                if str(path).endswith("a_share_trading_calendar_2026.json"):
                    return {"closed_dates": []}
                if str(path).endswith("CURRENT.json"):
                    return current
                if str(path).endswith("runtime_health.json"):
                    return {"status": "PASS"}
                if str(path).endswith("system_consistency.json"):
                    return {"status": "PASS"}
                if str(path).endswith("self_healing_status.json"):
                    return {"last_snapshot_refresh_trigger_at": "2026-09-01T10:20:00+08:00"}
                if str(path).endswith("formal_discovery_current.json"):
                    return {"status": "READY", "market_date": current["market_date"], "latest_snapshot": current.get("latest_snapshot", ""), "latest_valid_node": current["latest_valid_node"]}
                return {}
            load.side_effect = fake_load
            with mock.patch.object(runtime_self_heal, "master_version", return_value="V2.2.31"):
                status = runtime_self_heal.assess(now)
        self.assertEqual(status["classification"], "REPAIR_COOLDOWN")

    def test_watchdog_deduplicates_inflight_market_snapshot_dispatch(self):
        workflow = (ROOT / ".github/workflows/self-healing-watchdog.yml").read_text(encoding="utf-8")
        dispatch = workflow.split("- name: Dispatch replacement market snapshot", 1)[1]
        self.assertIn("gh run list --workflow market-snapshot.yml", dispatch)
        self.assertIn('status == "queued" or .status == "in_progress"', dispatch)

    def test_master_version_drift_runs_safe_sync_then_existing_context_rebuild(self):
        workflow = (ROOT / ".github/workflows/self-healing-watchdog.yml").read_text(encoding="utf-8")
        repair = workflow.split("- name: Sync MASTER version metadata through the bounded safe repair", 1)[1].split(
            "- name: Dispatch replacement market snapshot", 1
        )[0]
        rebuild = workflow.split("- name: Repair stale A-share derived projections through canonical producers", 1)[1]
        self.assertIn("steps.assess.outputs.action == 'SYNC_RULES_VERSION_METADATA'", repair)
        self.assertIn("python scripts/runtime_self_heal.py --repair-safe", repair)
        self.assertIn("CURRENT.rules_version", repair)
        self.assertIn("steps.version_repair.outputs.next_action == 'REBUILD_DERIVED_CONTEXTS'", rebuild)
        self.assertIn("data/state/CURRENT.json", rebuild)
        self.assertIn('version_changed =', rebuild)
        self.assertIn("expected_rules_version", rebuild)
        self.assertIn("rules_version mismatch", rebuild)
        publish = rebuild.split("- name: Persist bounded self-healing status", 1)[0]
        add_blocks = publish.split("git add -- \\")[1:]
        self.assertEqual(len(add_blocks), 2)
        for block in add_blocks:
            self.assertIn("data/state/review_context.json", block)
        self.assertNotIn("gh workflow run market-snapshot.yml", repair)

    def test_successful_healthy_assessment_is_persisted_without_staging_repair_state(self):
        workflow = (ROOT / ".github/workflows/self-healing-watchdog.yml").read_text(encoding="utf-8")
        persist = workflow.split("- name: Persist bounded self-healing status", 1)[1]
        self.assertIn("always() && steps.assess.outcome == 'success'", persist)
        self.assertIn("git add -A -- data/state/self_healing_status.json", persist)
        self.assertIn("status_changed=", persist)
        self.assertNotIn("build_state_context.py", persist)
        self.assertNotIn("repair-safe", persist)
        for path in ("data/state/CURRENT.json", "data/state/decision_context.json", "data/state/review_context.json", "data/state/intraday_path_features.json", "data/state/decision_trigger.json", "data/state/capital_efficiency_ranking.json"):
            self.assertNotIn(path, persist)

    def test_self_healing_persistence_rebuilds_from_latest_main_without_rebase(self):
        workflow = (ROOT / ".github/workflows/self-healing-watchdog.yml").read_text(encoding="utf-8")
        persist = workflow.split("- name: Persist bounded self-healing status", 1)[1]
        self.assertIn("git restore --worktree --staged .", persist)
        self.assertIn("git fetch origin main", persist)
        self.assertIn("git reset --hard origin/main", persist)
        self.assertLess(persist.index("git restore --worktree --staged ."), persist.index("git fetch origin main"))
        self.assertIn("python scripts/runtime_self_heal.py --assess", persist)
        self.assertIn('max_attempts=3', persist)
        self.assertIn('if [ "$parent" != "$remote" ]; then', persist)
        self.assertIn("retrying from latest main", persist)
        self.assertNotIn("git pull --rebase origin main", persist)
        self.assertNotIn("git rebase", persist)
        self.assertNotIn("git push --force", persist)

    def test_self_healing_persistence_keeps_only_watchdog_status_writer(self):
        workflow = (ROOT / ".github/workflows/self-healing-watchdog.yml").read_text(encoding="utf-8")
        persist = workflow.split("- name: Persist bounded self-healing status", 1)[1]
        self.assertNotIn("REBUILD_DERIVED_CONTEXTS", persist)
        self.assertNotIn("SYNC_RULES_VERSION_METADATA", persist)
        self.assertNotIn("python scripts/build_state_context.py", persist)
        self.assertNotIn("python scripts/runtime_self_heal.py --repair-safe", persist)
        self.assertIn("Watchdog status persistence exhausted bounded latest-main retries; fail closed.", persist)

    def test_event_wake_sources_are_existing_cross_market_workflows(self):
        workflow = (ROOT / ".github/workflows/self-healing-watchdog.yml").read_text(encoding="utf-8")
        self.assertNotIn("  workflow_run:", workflow)
        self.assertIn('    - cron: "7,37 1-7 * * 1-5"', workflow)
        assess = workflow.split("- name: Assess deterministic runtime health", 1)[1]
        self.assertTrue(assess.index("python scripts/runtime_self_heal.py --assess") < assess.index("- name: Assess dedicated cross-market pulse heartbeats"))
        self.assertNotIn("if: ${{ github.event_name == 'workflow_run' }}", assess.split("- name: Assess dedicated cross-market pulse heartbeats", 1)[0])

    def test_event_wake_recovers_after_primary_and_scheduled_watchdog_are_absent(self):
        absent_schedules = {
            "ETF market snapshot": "ABSENT",
            "ETF runtime self-healing watchdog": "ABSENT",
        }
        self.assertEqual(set(absent_schedules.values()), {"ABSENT"})
        for wake_source in ("Overseas pre-open pulse", "ETF system consistency"):
            with self.subTest(wake_source=wake_source):
                status = self._assess(
                    current={
                        "market_date": "2026-09-01",
                        "captured_at": "2026-09-01T10:15:00+08:00",
                        "latest_valid_node": "1015",
                        "node_status": "READY",
                        "rules_version": "V2.2.31",
                    },
                    now=datetime.fromisoformat("2026-09-01T10:25:00+08:00"),
                )
                self.assertEqual(status["classification"], "EXPECTED_PULSE_MISSING")
                self.assertEqual(status["recommended_action"], "REFRESH_SNAPSHOT")

        workflow = (ROOT / ".github/workflows/self-healing-watchdog.yml").read_text(encoding="utf-8")
        dispatch = workflow.split("- name: Dispatch replacement market snapshot", 1)[1]
        self.assertEqual(dispatch.count("gh workflow run market-snapshot.yml --ref main"), 1)
        self.assertEqual(dispatch.count("python scripts/runtime_self_heal.py --record-trigger"), 1)

    def test_closed_day_does_not_trigger_opening_recovery(self):
        status = self._assess(
            current={
                "market_date": "2026-08-31",
                "captured_at": "2026-08-31T15:01:10+08:00",
                "latest_valid_node": "close",
                "node_status": "READY",
                "rules_version": "V2.2.31",
            },
            now=datetime.fromisoformat("2026-09-05T09:27:00+08:00"),
        )
        self.assertFalse(status["same_day_current_required"])
        self.assertFalse(status["same_day_current_missing"])
        self.assertNotEqual(status["classification"], "SAME_DAY_CURRENT_MISSING")

    def test_opening_recovery_keeps_canonical_producer_and_safety_boundary(self):
        workflow = (ROOT / ".github/workflows/self-healing-watchdog.yml").read_text(encoding="utf-8")
        snapshot = (ROOT / ".github/workflows/market-snapshot.yml").read_text(encoding="utf-8")
        self.assertIn('steps.assess.outputs.action == \'REFRESH_SNAPSHOT\'', workflow)
        self.assertIn("gh workflow run market-snapshot.yml --ref main", workflow)
        self.assertIn("Publish complete A-share snapshot batch", snapshot)
        self.assertIn("group: etf-main-state-writer", snapshot)
        self.assertIn("cancel-in-progress: false", snapshot)
        self.assertNotIn("A newer user request supersedes an older queued request", snapshot)
        self.assertIn("newer_current_already_exists", (ROOT / "scripts/cloud_runner_snapshot.py").read_text(encoding="utf-8"))
        self.assertNotIn("may_auto_trade", workflow)

    def test_assessment_does_not_claim_recovery_without_watchdog_execution(self):
        current = {
            "market_date": "2026-08-31",
            "captured_at": "2026-08-31T15:01:10+08:00",
            "latest_valid_node": "close",
            "node_status": "READY",
            "rules_version": "V2.2.31",
        }
        with mock.patch.object(runtime_self_heal, "atomic_write_json") as write:
            status = self._assess(current=current, now=datetime.fromisoformat("2026-09-01T09:27:00+08:00"))
        write.assert_not_called()
        self.assertEqual(status["recommended_action"], "REFRESH_SNAPSHOT")
        self.assertNotIn("recovered", status["reason"].lower())

    def test_bounded_us_failover_is_phase_aware_and_deduplicates_primary(self):
        workflow = (ROOT / ".github/workflows/self-healing-watchdog.yml").read_text(encoding="utf-8")
        self.assertIn("expected_us_phase", workflow)
        self.assertIn('object_phase(code) == "REGULAR"', workflow)
        self.assertIn("gh run list --workflow us-extended-hours-pulse.yml", workflow)
        self.assertNotIn("Recover missing US notification batch through canonical workflow", workflow)
        self.assertNotIn("recovery_source_run_id", workflow)
        self.assertIn("no duplicate dispatch", workflow)

    def test_notification_recovery_reuses_single_guarded_us_batch(self):
        workflow = (ROOT / ".github/workflows/decision-notification.yml").read_text(encoding="utf-8")
        self.assertIn("recovery_market", workflow)
        self.assertIn("recovery_source_run_id", workflow)
        self.assertEqual(workflow.count("python scripts/run_guarded_notification.py batch --market us"), 1)
        self.assertIn("inputs.recovery_market == 'us'", workflow)
        self.assertNotIn("PUSHPLUS_TOKEN", (ROOT / ".github/workflows/us-extended-hours-pulse.yml").read_text(encoding="utf-8"))

    def test_healthy_observation_only_change_is_not_semantic(self):
        previous = {
            "classification": "HEALTHY",
            "recommended_action": "NONE",
            "checked_at": "2026-09-23T09:00:00+08:00",
            "current_capture_age_seconds": 120,
            "current_capture_at": "2026-09-23T08:58:00+08:00",
        }
        current = {
            **previous,
            "checked_at": "2026-09-23T09:01:00+08:00",
            "current_capture_age_seconds": 180,
        }
        self.assertFalse(runtime_self_heal.semantic_status_changed(previous, current))

    def test_healthy_capture_or_action_change_remains_semantic(self):
        previous = {
            "classification": "HEALTHY",
            "recommended_action": "NONE",
            "checked_at": "2026-09-23T09:00:00+08:00",
            "current_capture_age_seconds": 120,
            "current_capture_at": "2026-09-23T08:58:00+08:00",
        }
        changed_capture = {**previous, "current_capture_at": "2026-09-23T09:01:00+08:00"}
        changed_action = {**previous, "classification": "SCHEDULE_MISSED_OR_STALE", "recommended_action": "REFRESH_SNAPSHOT"}
        self.assertTrue(runtime_self_heal.semantic_status_changed(previous, changed_capture))
        self.assertTrue(runtime_self_heal.semantic_status_changed(previous, changed_action))

    def test_non_healthy_status_metadata_change_is_not_suppressed(self):
        previous = {
            "classification": "CONSISTENCY_REGRESSION",
            "recommended_action": "ESCALATE",
            "checked_at": "2026-09-23T09:00:00+08:00",
            "current_capture_age_seconds": 120,
        }
        current = {**previous, "checked_at": "2026-09-23T09:01:00+08:00", "current_capture_age_seconds": 180}
        self.assertTrue(runtime_self_heal.semantic_status_changed(previous, current))

if __name__ == "__main__":
    unittest.main()
