from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from scripts.discovery_status_projection import build_discovery_status, render_dashboard_discovery_section
from scripts.sync_formal_files import sync_dashboard_projection

ROOT = Path(__file__).resolve().parents[1]


class DiscoveryStatusProjectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.current = {"market_date": "2026-12-30", "latest_valid_node": "close",
                        "latest_snapshot": "data/market/snapshots/2026-12-30_191650.json",
                        "captured_at": "2026-12-30T19:16:50+08:00"}
        self.snapshot = {"market_date": self.current["market_date"], "node": "close", "objects": []}
        self.identity = self.digest(self.snapshot)
        self.generated = "2026-12-30T19:18:38+08:00"
        self.candidates = [
            {"code": "159201", "name": "Fixture A", "data_availability": "READY",
             "opportunity_path": "RELATIVE_STRENGTH_SWITCH", "research_priority": {"horizon": "T+5"}, "path_evidence": [{"path": "RELATIVE_STRENGTH_SWITCH"}]},
            {"code": "159221", "name": "Fixture B", "data_availability": "PRICE_ONLY",
             "opportunity_path": "COMPRESSION_RELEASE", "research_priority": {"horizon": "T+10"}, "path_evidence": [{"path": "COMPRESSION_RELEASE"}]},
            {"code": "159259", "name": "Fixture C", "data_availability": "SHORT_HISTORY_LIMITED",
             "opportunity_path": "SHORT_HISTORY_STRUCTURE", "research_priority": {"horizon": "T+5"}},
        ]
        self.scan = {
            "status": "RESEARCH_SCAN_COMPLETE_WITH_AVAILABLE_EVIDENCE", "research_coverage_status": "PARTIAL",
            "coverage": {"passed_identity_count": 1842, "observable_research_count": 665,
                         "identity_with_path_count": 662, "not_observable_count": 1177},
            "highlight_count": 3, "formal_handoff_count": 3,
            "path_counts": {"RELATIVE_STRENGTH_SWITCH": 113, "COMPRESSION_RELEASE": 558},
            "horizon_path_competition": {"T+5": {}, "T+10": {}}, "priority_order": [{"code": "private-full-list"}],
        }
        self.discovery = {**self.current, "generated_at_beijing": self.generated,
                          "generation_identity": f"DISCOVERY:2026-12-30:close:{self.identity}",
                          "source_snapshot_identity": self.identity, "status": "DEGRADED", "coverage_status": "PARTIAL",
                          "candidate_count": 3, "discovery": {
                              "research_scan": self.scan,
                              "research_highlights": [{"code": x["code"], "horizon": x["research_priority"]["horizon"]} for x in self.candidates],
                              "candidates": self.candidates,
                              "history_prefilter_count": 1276, "history_validation_unattempted_count": 1247,
                              "research_feedback": {"outcomes": {"status": "CHECKED", "cohort_coverage": ["private-full-detail"]}},
                          }}
        self.pulse = {"latest": {"identity": self.discovery["generation_identity"],
                                 "source_snapshot_identity": self.identity,
                                 "latest_snapshot": self.current["latest_snapshot"]}}
        self.decision = {"current": copy.deepcopy(self.current),
                         "discovery_opportunity_batch_consistency": {
                             "status": "ALIGNED", "analysis_ready": False,
                             "discovery_generated_at_beijing": self.generated,
                             "opportunity_source_generated_at_beijing": self.generated,
                             "discovery_latest_snapshot": self.current["latest_snapshot"],
                             "opportunity_source_latest_snapshot": self.current["latest_snapshot"],
                         },
                         "capital_efficiency_ranking": {
                             "source_discovery_generated_at_beijing": self.generated,
                             "source_discovery_latest_snapshot": self.current["latest_snapshot"],
                             "source_discovery_market_date": self.current["market_date"],
                             "source_discovery_latest_valid_node": self.current["latest_valid_node"],
                             "formal_discovery_candidate_count": 3, "formal_discovery_ingress_status": "FORMAL_EVALUATION_INPUT",
                             "observation_eligibility_inputs": [
                                 {"code": x["code"], "formal_quote_status": "UNAVAILABLE"} for x in self.candidates
                             ],
                         }}
        self.opportunity = {**self.current, "source_discovery_generated_at_beijing": self.generated,
                            "source_discovery_latest_snapshot": self.current["latest_snapshot"],
                            "status": "PENDING_MASTER_DECISION", "opportunity_count": None,
                            "decision_owner": "MASTER_FORMAL_DECISION", "opportunities": []}
        self.save()

    @staticmethod
    def digest(data):
        return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def put(self, path, data):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return p

    def save(self):
        self.put("data/state/CURRENT.json", self.current)
        self.put(self.current["latest_snapshot"], self.snapshot)
        self.put("data/state/formal_discovery_current.json", self.discovery)
        self.put("data/state/discovery_pulse_latest.json", self.pulse)
        self.put("data/state/decision_context.json", self.decision)
        self.put("data/state/formal_opportunity_current.json", self.opportunity)

    def quote(self, row, freshness="SESSION_REFERENCE", executable=False, identity=None):
        row["formal_quote_status"] = "SESSION_REFERENCE_READY" if freshness == "SESSION_REFERENCE" else "READY"
        row["discovery_evidence"] = {"formal_quote_status": row["formal_quote_status"], "formal_quote": {
            "symbol": row["code"] + ".SZ", "latest_price": 1.25, "freshness": freshness,
            "bound_snapshot_identity": self.identity if identity is None else identity,
            "data_time_beijing": "2026-12-30T15:00:00+08:00",
        }, "formal_quote_evidence_fitness": {"object_fact": True, "executable_price": executable}}

    def test_actual_schema_counts_distinct_research_handoff_and_quote_availability(self):
        result = build_discovery_status(self.root)
        self.assertEqual(result["projection_status"], "ALIGNED_CURRENT_NODE")
        self.assertEqual(result["research_scan"]["coverage"]["observable_research_count"], 665)
        self.assertEqual(result["research_scan"]["coverage"]["not_observable_count"], 1177)
        self.assertEqual(result["candidate_count"], 3)
        self.assertEqual(result["candidate_research_data_availability_counts"], {"READY": 1, "PRICE_ONLY": 1, "SHORT_HISTORY_LIMITED": 1})
        self.assertEqual(result["highlight_horizon_counts"], {"T+5": 2, "T+10": 1})
        self.assertEqual(result["formal_handoff"]["count"], 3)
        self.assertFalse(result["formal_handoff"]["analysis_ready"])
        self.assertEqual(result["formal_candidate_quotes"]["unavailable_count"], 3)
        self.assertEqual(result["formal_opportunity"]["status"], "PENDING_MASTER_DECISION")
        self.assertIsNone(result["formal_opportunity"]["count"])
        self.assertEqual(result["provider_acquisition_diagnostics"]["history_prefilter_count"], 1276)
        self.assertNotIn("priority_order", result["research_scan"])
        self.assertNotIn("cohort_coverage", result["research_feedback_summary"]["outcomes"])

    def test_close_reference_and_unavailable_are_separate_and_never_executable(self):
        rows = self.decision["capital_efficiency_ranking"]["observation_eligibility_inputs"]
        self.quote(rows[0])
        self.quote(rows[1], freshness="FRESH", executable=True)  # inconsistent on verified close
        self.save()
        result = build_discovery_status(self.root)
        counts = result["formal_candidate_quotes"]
        self.assertEqual(counts["reference_count"], 1)
        self.assertEqual(counts["executable_count"], 0)
        self.assertEqual(counts["unconfirmed_count"], 1)
        self.assertEqual(counts["unavailable_count"], 1)
        self.assertEqual(result["candidate_research_data_availability_counts"]["SHORT_HISTORY_LIMITED"], 1)

    def test_quote_snapshot_binding_and_semantic_freshness(self):
        self.current["latest_valid_node"] = "live"
        self.discovery["latest_valid_node"] = "live"
        self.decision["current"]["latest_valid_node"] = "live"
        self.decision["capital_efficiency_ranking"]["source_discovery_latest_valid_node"] = "live"
        self.opportunity["latest_valid_node"] = "live"
        rows = self.decision["capital_efficiency_ranking"]["observation_eligibility_inputs"]
        self.quote(rows[0], freshness="FRESH", executable=True)
        self.quote(rows[1], freshness="FRESH", executable=True, identity="different-batch")
        self.quote(rows[2])
        del rows[2]["discovery_evidence"]["formal_quote"]["bound_snapshot_identity"]
        self.save()
        counts = build_discovery_status(self.root)["formal_candidate_quotes"]
        self.assertEqual(counts["executable_count"], 1)
        self.assertEqual(counts["reference_count"], 0)
        self.assertEqual(counts["unconfirmed_count"], 2)

    def test_stale_missing_and_corrupted_sources_do_not_display_numeric_zero(self):
        self.current["latest_snapshot"] = "data/market/snapshots/new.json"
        self.put("data/state/CURRENT.json", self.current)
        result = build_discovery_status(self.root)
        self.assertEqual(result["projection_status"], "DISCOVERY_NOT_SAME_CURRENT_NODE")
        self.assertIsNone(result["candidate_count"])
        self.assertIsNone(result["formal_candidate_quotes"]["reference_count"])
        self.current["latest_snapshot"] = self.discovery["latest_snapshot"]
        self.put("data/state/CURRENT.json", self.current)
        self.put(self.current["latest_snapshot"], {"changed": True})
        self.assertEqual(build_discovery_status(self.root)["projection_status"], "DISCOVERY_SOURCE_SNAPSHOT_IDENTITY_MISMATCH")
        self.put(self.current["latest_snapshot"], self.snapshot)
        (self.root / "data/state/formal_discovery_current.json").unlink()
        result = build_discovery_status(self.root)
        self.assertEqual(result["projection_status"], "CURRENT_OR_DISCOVERY_MISSING")
        self.assertIsNone(result["candidate_count"])
        self.assertIn("不能解释为零候选或零机会", render_dashboard_discovery_section(self.root))

    def test_stale_decision_candidate_set_mismatch_and_pending_stage_are_unknown(self):
        self.decision["capital_efficiency_ranking"]["source_discovery_generated_at_beijing"] = "old"
        self.save()
        result = build_discovery_status(self.root)
        self.assertEqual(result["candidate_count"], 3)
        self.assertIsNone(result["formal_handoff"]["count"])
        self.assertIsNone(result["formal_candidate_quotes"]["unavailable_count"])
        self.decision["capital_efficiency_ranking"]["source_discovery_generated_at_beijing"] = self.generated
        self.decision["capital_efficiency_ranking"]["observation_eligibility_inputs"].pop()
        self.save()
        self.assertEqual(build_discovery_status(self.root)["formal_handoff"]["status"], "DECISION_CONTEXT_CANDIDATE_SET_MISMATCH")
        result = build_discovery_status(self.root, consume_decision=False)
        self.assertEqual(result["formal_handoff"]["status"], "DECISION_STAGE_NOT_COMPLETED")
        self.assertIsNone(result["formal_candidate_quotes"]["reference_count"])

    def test_zero_is_only_complete_or_explicit_decided_zero(self):
        self.discovery["candidate_count"] = 0
        self.discovery["discovery"]["candidates"] = []
        self.scan["highlight_count"] = 0
        self.scan["formal_handoff_count"] = 0
        self.discovery["discovery"]["research_highlights"] = []
        self.decision["capital_efficiency_ranking"]["observation_eligibility_inputs"] = []
        self.decision["capital_efficiency_ranking"]["formal_discovery_candidate_count"] = 0
        self.save()
        result = build_discovery_status(self.root)
        self.assertEqual(result["candidate_count"], 0)
        self.assertEqual(result["candidate_set_status"], "PARTIAL_NO_OBSERVED_RESEARCH_CANDIDATES")
        self.assertIn("覆盖降级", render_dashboard_discovery_section(self.root))
        self.assertIsNone(result["formal_opportunity"]["count"])
        self.discovery["status"] = "READY"
        self.discovery["coverage_status"] = "COMPLETE"
        self.opportunity["status"] = "DECIDED"
        self.opportunity["opportunity_count"] = 0
        self.save()
        result = build_discovery_status(self.root)
        self.assertEqual(result["candidate_set_status"], "COMPLETE_NO_RESEARCH_CANDIDATES")
        self.assertEqual(result["formal_opportunity"]["count"], 0)
        self.assertIn("机会数量 0", render_dashboard_discovery_section(self.root))

    def test_existing_writer_accepts_new_context_before_write_and_preserves_canonical_facts(self):
        stale = copy.deepcopy(self.decision)
        stale["capital_efficiency_ranking"]["source_discovery_generated_at_beijing"] = "old"
        self.put("data/state/decision_context.json", stale)
        account = self.put("data/state/account_fact.json", {"positions": [], "total_asset": 1000,
                                                            "stock_market_value": 0, "cash": 1000})
        trade = self.put("events/trades/fixture.json", {"quantity": 1})
        self.put("config/market/etf_monitor_universe.json", {"objects": [{"code": "510300", "name": "Fixture monitored ETF"}]})
        dashboard = self.root / "ETF当前状态_DASHBOARD.md"
        dashboard.write_text("# ETF当前状态_DASHBOARD\n<!-- AUTO_STATE_SYNC_START -->\nold\n<!-- AUTO_STATE_SYNC_END -->\nunaltered footer\n")
        frozen = {p: p.read_bytes() for p in (account, trade, self.root / "data/state/decision_context.json")}
        result = sync_dashboard_projection(self.root, decision_context=self.decision)
        self.assertTrue(result["dashboard_changed"])
        text = dashboard.read_text()
        self.assertIn("正式评估交接：3 个同批研究输入", text)
        self.assertIn("尚不可观测 1,177", text)
        self.assertIn("unaltered footer", text)
        self.assertEqual(text.count("### 全市场机会发现（研究）"), 1)
        self.assertNotIn("Fixture A", text)
        self.assertTrue(all(p.read_bytes() == before for p, before in frozen.items()))
        second = sync_dashboard_projection(self.root, decision_context=self.decision)
        self.assertFalse(second["dashboard_changed"])

    def test_summary_no_new_publish_cannot_relabel_newer_main_as_this_run(self):
        summary = self.root / "summary.md"
        output = subprocess.check_output(
            ["python", str(ROOT / "scripts/discovery_status_projection.py"), "--root", str(self.root),
             "--publication-outcome", "success", "--derived-outcome", "success"],
            env={**os.environ, "GITHUB_STEP_SUMMARY": str(summary)},
        )
        self.assertEqual(json.loads(output)["publication_status"], "NO_NEW_PUBLICATION_BY_THIS_RUN")
        self.assertNotIn("665", summary.read_text())

    def test_workflow_summary_after_canonical_publish_and_handoff(self):
        source = (ROOT / ".github/workflows/market-snapshot.yml").read_text()
        self.assertLess(source.index("Discovery summary identity mismatch"), source.index("Publish complete A-share snapshot batch"))
        self.assertLess(source.index("Rebuild derived decision context"), source.index("Write authoritative snapshot and Discovery summary"))
        self.assertLess(source.index("Hand off a verified close to canonical consistency"), source.index("Write authoritative snapshot and Discovery summary"))
        self.assertIn("scripts/discovery_status_projection.py --published-commit", source)


if __name__ == "__main__":
    unittest.main()
