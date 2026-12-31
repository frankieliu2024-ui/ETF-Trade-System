from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest

from scripts.state_manager import (
    _extend_capital_comparison_with_discovery,
    _extend_analysis_coverage_with_discovery,
    _discovery_batch_readiness,
    _formal_discovery_consumer_view,
    formal_discovery_candidates,
    project_discovery_research_evidence,
)
from scripts.pulse_history import append_pulse_history


class DiscoveryResearchConsumerContractTests(unittest.TestCase):
    def test_all_research_candidates_receive_identical_formal_review_boundary(self):
        common = {"historical_context": {"status": "READY"}, "opportunity_path": "DEEP_ADJUSTMENT_REVERSAL",
                  "path_evidence": {"return_20d_pct": -12, "invalidation": "0.8"}, "research_priority": "RESEARCH_FIRST"}
        items = [
            {**common, "code": "159201", "formal_quote_status": "UNAVAILABLE", "data_availability": "READY"},
            {**common, "code": "159221", "formal_quote_status": "READY", "default_recommendation": "BUY", "candidate_selection_tier": "QUALIFIED"},
            {**common, "code": "510100", "formal_quote_status": "SESSION_REFERENCE_READY", "recommendation_status": "EARLY_TRIAL_EVALUATION_REQUIRED", "candidate_selection_tier": "EARLY"},
            {**common, "code": "561560", "historical_context": {"status": "SHORT_HISTORY_LIMITED"}, "formal_quote_status": "READY", "candidate_selection_tier": "WATCH_ONLY"},
            {**common, "code": "159327", "object_role": "HOLDING"},
        ]
        original = {"discovery": {"candidates": items}, "status": "READY", "coverage_status": "COMPLETE",
                    "buy_amount_precheck": {"by_code": {"159201": {"min_amount": 30000}}}}
        immutable = copy.deepcopy(original)
        result = _extend_capital_comparison_with_discovery({}, original)
        self.assertEqual(original, immutable)
        self.assertEqual(result["formal_discovery_candidate_count"], 4)
        self.assertEqual(result["formal_discovery_ingress_status"], "FORMAL_EVALUATION_INPUT")
        self.assertTrue(result["formal_discovery_included"])
        inputs = {x["code"]: x for x in result["observation_eligibility_inputs"]}
        self.assertEqual(set(inputs), {"159201", "159221", "510100", "561560"})
        self.assertEqual(len({item["action_boundary"] for item in inputs.values()}), 1)
        self.assertEqual(inputs["159201"]["research_data_availability"], "READY")
        self.assertEqual(inputs["159201"]["data_availability"], "UNAVAILABLE")
        self.assertEqual(inputs["510100"]["data_availability"], "REFERENCE_READY")
        self.assertEqual(inputs["561560"]["data_availability"], "READY")
        self.assertEqual(inputs["561560"]["research_data_availability"], "SHORT_HISTORY_LIMITED")
        for item in inputs.values():
            self.assertTrue(item["research_input"])
            # A formal-consumer prior is not an archived Discovery vote or
            # an executable permission, even for partial/unavailable data.
            self.assertEqual(item["default_recommendation"], "BUY")
            self.assertIn("可反驳", item["action_boundary"])
            self.assertIn("5000元Trial", item["action_boundary"])
            self.assertEqual(item["formal_opportunity_qualification"], "PENDING_MASTER_DECISION")
            self.assertEqual(item["category"], "OBSERVATION_EVALUATION_INPUT")  # protocol, not eligibility
            self.assertNotIn("early_trial_evaluation_required", item)
            evidence = item["discovery_evidence"]
            self.assertEqual(evidence["category"], "DISCOVERY_RESEARCH_INPUT")
            self.assertEqual(evidence["eligibility"], "DISCOVERY_RESEARCH_EVIDENCE")
            self.assertNotIn("candidate_selection_tier", evidence)
            self.assertNotIn("default_recommendation", evidence)
            for field in ("trial_confirm_permission", "trade_signal", "decision_output_generated",
                          "auto_promote_to_observation", "formal_opportunity_qualification"):
                self.assertNotIn(field, evidence)
            self.assertEqual(evidence["path_evidence"], common["path_evidence"])
        from scripts.context_read_projection import compact_decision
        context = compact_decision({"formal_etf_discovery": original, "capital_efficiency_ranking": result})
        self.assertEqual(
            [x["default_recommendation"] for x in context["capital_efficiency_ranking"]["observation_eligibility_inputs"]],
            ["BUY"] * len(inputs),
        )
        self.assertEqual(_extend_capital_comparison_with_discovery({}, {})["observation_eligibility_inputs"], [])
        coverage = _extend_analysis_coverage_with_discovery({}, original)
        self.assertEqual(coverage["discovered_etfs_total"], 4)
        self.assertEqual(coverage["discovered_etfs_research_available"], 4)

    def test_formal_read_view_never_reuses_producer_permission_or_mutates_archive(self):
        row = {"code": "159201", "category": "OBSERVATION_EVALUATION_INPUT",
               "trial_confirm_permission": False, "trade_signal": None,
               "decision_output_generated": False, "auto_promote_to_observation": False,
               "default_recommendation": "OLD", "recommendation_status": "OBSERVATION_ONLY",
               "formal_quote_status": "READY", "path_evidence": [{"path": "TREND_PULLBACK"}]}
        for raw in ({"candidates": [row]}, {"discovery": {"candidates": [row]}}):
            original = copy.deepcopy(raw)
            view = _formal_discovery_consumer_view(raw)
            candidate = (view.get("discovery") or view)["candidates"][0]
            for field in ("trial_confirm_permission", "trade_signal", "decision_output_generated",
                          "auto_promote_to_observation", "default_recommendation", "recommendation_status"):
                self.assertNotIn(field, candidate)
            self.assertEqual(candidate["path_evidence"], row["path_evidence"])
            self.assertEqual(candidate["formal_quote_status"], "READY")
            self.assertEqual(raw, original)

    def test_partial_coverage_does_not_exclude_aligned_candidates(self):
        source = {"status": "DEGRADED", "coverage_status": "PARTIAL", "market_date": "2026-12-31",
                  "latest_valid_node": "live", "latest_snapshot": "same.json", "generated_at_beijing": "same-time",
                  "candidates": [{"code": "159201", "formal_quote_status": "READY", "trial_confirm_permission": False},
                                 {"code": "159221", "formal_quote_status": "READY", "data_availability": "SHORT_HISTORY_LIMITED"}]}
        ranking = _extend_capital_comparison_with_discovery({}, source)
        batch = _discovery_batch_readiness(source, ranking)
        self.assertEqual(batch["status"], "ALIGNED")
        self.assertFalse(batch["analysis_ready"])  # whole-market coverage only
        self.assertTrue(batch["partial_object_evidence_available"])
        self.assertEqual([r["code"] for r in ranking["observation_eligibility_inputs"]], ["159201", "159221"])
        self.assertEqual([r["default_recommendation"] for r in ranking["observation_eligibility_inputs"]], ["BUY", "BUY"])

    def test_legacy_tier_and_actions_are_not_reinterpreted_as_research_rank(self):
        legacy = {"code": "159201", "candidate_selection_tier": "QUALIFIED", "default_recommendation": "BUY",
                  "discovery_tier": "A", "admission_basis": {"status": "ADMITTED", "route": "CONTINUATION",
                    "state_confirmation": ["PERSISTENT_TREND"], "discovery_tier": "A"},
                  "active_early_evidence": {"path": "EARLY_FIRST_RECLAIM", "previous_high": 1.2,
                    "authority": "EARLY_TRIAL_ELIGIBILITY_EVALUATION_ONLY_MASTER_DECIDES"}}
        frozen = copy.deepcopy(legacy)
        projected = project_discovery_research_evidence(legacy)
        self.assertEqual(legacy, frozen)
        self.assertNotIn("research_priority", projected)
        self.assertNotIn("admission_basis", projected)
        self.assertNotIn("status", projected["path_evidence"]["historical_structure"])
        self.assertEqual(projected["path_evidence"]["historical_structure"]["state_confirmation"], ["PERSISTENT_TREND"])
        self.assertEqual(projected["path_evidence"]["active_early_evidence"]["previous_high"], 1.2)
        self.assertNotIn("authority", projected["path_evidence"]["active_early_evidence"])
        # The archival schema reader still returns the exact historic row.
        self.assertEqual(formal_discovery_candidates({"candidates": [legacy]}), [frozen])

    def test_pulse_new_research_fields_and_frozen_legacy_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "data/state"
            state.mkdir(parents=True)
            legacy = {"market_date": "2026-12-30", "identity": "legacy",
                      "formed_at_beijing": "2026-12-30T10:00:00+08:00",
                      "candidates": [{"code": "159201", "candidate_selection_tier": "QUALIFIED",
                                      "recommendation_status": "BUY_UNLESS_DISPROVED"}]}
            (state / "discovery_pulse_index.json").write_text(json.dumps({"days": {"2026-12-30": [legacy]}}))
            new = {"market_date": "2026-12-30", "generated_at_beijing": "2026-12-30T10:10:00+08:00",
                   "candidate_count": 1, "candidates": [{"code": "159201", "opportunity_path": "DEEP_ADJUSTMENT_REVERSAL",
                     "path_evidence": {"return_20d_pct": -12}, "research_priority": "RESEARCH_FIRST", "data_availability": "READY"}]}
            append_pulse_history(root, kind="DISCOVERY", payload=new, path="discovery.json", identity="research")
            result = json.loads((state / "discovery_pulse_index.json").read_text())
            self.assertEqual(result["days"]["2026-12-30"][0], legacy)
            row = result["latest"]["candidates"][0]
            self.assertEqual(row["candidate_signature"], "159201")
            self.assertEqual(row["path_evidence"], new["candidates"][0]["path_evidence"])
            self.assertEqual(row["research_priority"], "RESEARCH_FIRST")
            self.assertEqual(row["data_availability"], "READY")
            self.assertNotIn("candidate_selection_tier", row)
            self.assertNotIn("default_recommendation", row)
            self.assertEqual(row["recommendation_status"], "DISCOVERY_EVIDENCE_ONLY")


if __name__ == "__main__":
    unittest.main()


class CompactResearchReadProjectionTests(unittest.TestCase):
  def test_compact_research_consumption_projection(self):
    from scripts.build_query_context import _formal_discovery_read_projection
    source={"status":"READY","latest_snapshot":"same.json","candidate_count":1,
            "discovery":{"candidates":[{"code":"159001"}],"holding_reviews":[{"code":"159002"}],
                         "research_scan":{"priority_order":[{"code":"159001"}],"coverage":{"passed_identity_count":2}},
                         "research_trace":{"objects":[{"code":"159001","features":{"r5":2}}],"archive_path":"data/market/discovery_history/day.json"},
                         "research_highlights":[{"code":"159001"}]}}
    result=_formal_discovery_read_projection(source)
    assert result["latest_snapshot"]=="same.json"
    assert result["discovery"]["candidates"]==source["discovery"]["candidates"]
    assert result["discovery"]["holding_reviews"]==source["discovery"]["holding_reviews"]
    assert result["discovery"]["research_trace"]["object_count"]==1
    assert "objects" not in result["discovery"]["research_trace"]
    assert "priority_order" not in result["discovery"]["research_scan"]
    assert "objects" in source["discovery"]["research_trace"]
    assert "priority_order" in source["discovery"]["research_scan"]
