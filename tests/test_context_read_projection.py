import copy
import json
from pathlib import Path
from scripts.context_read_projection import (
    compact_decision, compact_discovery, compact_review, compact_pulse_duplicates,
    market_mirror_updates, read_market_projection, read_phase4_projection, read_projection_drift,
)
from scripts.build_intraday_path_features import snapshot_series
from datetime import datetime

def write(root,name,d):
    p=root/"data/state"/(name+".json")
    p.parent.mkdir(parents=True,exist_ok=True)
    p.write_text(json.dumps(d))

def test_mirror_repair_and_stale_request_never_read_back(tmp_path):
    current={"market_date":"2026-12-30","latest_snapshot":"today.json","captured_at":"2026-12-30T15:00:00+08:00","account_snapshot_id":"B","account_snapshot_version":2,"account_fact_updated_at":"15:30"}
    old={"market_date":"2026-11-20","source_snapshot":"old.json","status":"READY","indices":[{"price":99}]}
    good={"market_date":current["market_date"],"source_snapshot":"today.json","status":"READY","indices":[{"price":12}]}
    structure={**good,"items":[{"code":"159001"}]}
    path={"market_date":current["market_date"],"latest_snapshot":"today.json","features":[{"symbol":"159001"}]}
    decision={"current":current,"market_regime_context":good,"research_evidence":{"market_structure_context":structure},
              "intraday_path_features":path,"capital_efficiency_ranking":{"as_of":current["captured_at"],"read_only":True,"comparison_universe":[{"code":"159001"}]},
              "decision_trigger":{"read_only":True,"status":"NO_NEW_TRIGGER","request_bound":False,"requires_formal_reassessment":False}}
    write(tmp_path,"market_regime_context",old);write(tmp_path,"decision_context",decision)
    assert read_market_projection(tmp_path,current,"market_regime_context")==good
    assert read_phase4_projection(tmp_path,current,"capital_efficiency_ranking")==decision["capital_efficiency_ranking"]
    assert read_projection_drift(tmp_path,current)
    changes=market_mirror_updates(tmp_path,current,decision)
    assert set(changes)=={"market_regime_context","market_structure_context","intraday_path_features","capital_efficiency_ranking","decision_trigger"}
    assert changes["decision_trigger"]["requires_formal_reassessment"] is False
    assert changes["capital_efficiency_ranking"]["source_snapshot"]=="today.json"
    for k,v in changes.items():write(tmp_path,k,v)
    assert not read_projection_drift(tmp_path,current)
    # New account or snapshot cannot inherit old embedded facts.
    new={**current,"latest_snapshot":"next.json"}
    assert read_market_projection(tmp_path,new,"market_regime_context")["status"]=="MISSING_SAME_BATCH"
    assert read_phase4_projection(tmp_path,new,"decision_trigger")["status"]=="MISSING_SAME_BATCH"
    assert not market_mirror_updates(tmp_path,new,decision)
    d=copy.deepcopy(decision);d["decision_trigger"]["status"]="TRIGGERED"
    write(tmp_path,"decision_trigger",old)
    assert "decision_trigger" not in market_mirror_updates(tmp_path,current,d)

def sample_discovery():
    return {"latest_snapshot":"today.json","source_snapshot_identity":"node1","generation_identity":"g1",
            "buy_amount_precheck":{"x":1},"discovery":{
                "research_trace":{"detail_scope":"VERIFIED_DAILY_ARCHIVE_FULL_TRACE","archive_path":"data/market/discovery_history/2026-12-30.json","archive_node_identity":"node1","objects":[{"code":"159001","evidence":{"price":1}}]},
                "research_scan":{"priority_order":[{"code":"159001"}],"qualified_count":1},
                "candidates":[{"code":"159001","formal_quote":{"price":2}}],"holding_reviews":[{"code":"159002","risk":"x"}],
                "research_highlights":[{"code":"159001"}],"history_validation_audit":[{"code":"159003"}]
            }}

def test_compact_safe_only_verified_and_preserve_formal_fields():
    source=sample_discovery();orig=copy.deepcopy(source)
    result=compact_discovery(source)
    assert source==orig
    for k in ("candidates","holding_reviews","research_highlights","history_validation_audit"):
        assert result["discovery"][k]==source["discovery"][k]
    assert result["buy_amount_precheck"]==source["buy_amount_precheck"]
    assert result["discovery"]["research_trace"]["object_count"]==1
    assert "objects" not in result["discovery"]["research_trace"]
    assert result["discovery"]["research_detail_reference"]["archive_node_identity"]=="node1"
    assert compact_discovery(result)==result
    bad=copy.deepcopy(source);bad["discovery"]["research_trace"]["archive_node_identity"]="old"
    assert compact_discovery(bad)==bad
    assert compact_decision({"formal_etf_discovery":source,"risk":2})["risk"]==2

def test_duplicate_pulse_only_if_exact_and_full_index_preserved():
    pulse={"identity":"p","observations":[{"asset":"A","price":3}],"quality_status":"PASS"}
    seq=[pulse,{"identity":"p2","observations":[{"asset":"A","price":4}]}]
    context={"hyperliquid_pulse_index":{"latest":pulse,"pulse_sequence":seq},
             "hyperliquid_contribution":{"pulse_sequence":seq,"mapped_objects":[{"asset":"A"}]},
             "continuous_pulse_consumption":{"hyperliquid_latest":pulse},"decision_learning":{"status":"READY"},
             "formal_discovery":sample_discovery()}
    orig=copy.deepcopy(context)
    projected=compact_review(context)
    assert context==orig
    assert projected["hyperliquid_pulse_index"]==orig["hyperliquid_pulse_index"]
    assert projected["hyperliquid_contribution"]["mapped_objects"]==orig["hyperliquid_contribution"]["mapped_objects"]
    assert projected["hyperliquid_contribution"]["pulse_sequence_ref"]["count"]==2
    assert projected["continuous_pulse_consumption"]["hyperliquid_latest"]["detail_ref"]=="hyperliquid_pulse_index.latest"
    assert projected["decision_learning"]==orig["decision_learning"]
    assert compact_review(projected)==projected
    # A different sequence or latest is independent evidence, not redundant.
    context["hyperliquid_contribution"]["pulse_sequence"]=[seq[0]]
    context["continuous_pulse_consumption"]["hyperliquid_latest"]={"identity":"other"}
    assert compact_pulse_duplicates(context)==context

def test_path_excludes_post_current_capture(tmp_path):
    p=tmp_path/"data/market/snapshots";p.mkdir(parents=True)
    for h in (10,11):
        (p/f"2026-12-30_{h}0000.json").write_text(json.dumps({"market_date":"2026-12-30","quality_status":"PASS","captured_at_beijing":f"2026-12-30T{h}:00:00+08:00"}))
    series=snapshot_series(tmp_path,"2026-12-30",datetime.fromisoformat("2026-12-30T10:00:00+08:00"))
    assert len(series)==1 and "100000" in series[0][0]

def test_relative_research_requires_same_snapshot_and_delta(tmp_path):
    from scripts.state_manager import build_research_evidence_summary
    c={"market_date":"2026-12-30","latest_snapshot":"today.json"}
    write(tmp_path,"CURRENT",c)
    write(tmp_path,"research_context",{"market_date":"2026-11-20","status":"READY"})
    write(tmp_path,"relative_strength",{"market_date":"2026-11-20","source_snapshot":"old.json","items":[{"code":"159001","close_return_pct":6}]})
    write(tmp_path,"research_evidence_delta",{"market_date":"2026-11-20","source_snapshot":"old.json","items":[{"code":"159001","delta_from_prior_research_node":{"direction":"IMPROVED"}}]})
    summary=build_research_evidence_summary(tmp_path)
    assert summary["status"]=="MISSING_SAME_BATCH" and not summary["use_in_current_decision"] and summary["etf_evidence"]==[]
    write(tmp_path,"relative_strength",{"market_date":c["market_date"],"source_snapshot":"today.json","as_of_beijing":"T","coverage_scope":"OBSERVED_CORE_SNAPSHOT_SUBSET","items":[{"code":"159001","close_return_pct":2}]})
    summary=build_research_evidence_summary(tmp_path)
    assert summary["status"]=="READY" and summary["etf_evidence"][0]["close_return_pct"]==2
    assert summary["etf_evidence"][0]["evidence_delta"]=={} and summary["historical_research_source"]["market_date"]=="2026-11-20"
    write(tmp_path,"research_evidence_delta",{"market_date":c["market_date"],"source_snapshot":"today.json","as_of_beijing":"T","items":[{"code":"159001","delta_from_prior_research_node":{"direction":"UNKNOWN"}}]})
    assert build_research_evidence_summary(tmp_path)["etf_evidence"][0]["evidence_delta"]["direction"]=="UNKNOWN"

def test_exact_compact_reference_validation(tmp_path):
    from scripts.context_read_projection import validate_context_references
    current={"market_date":"2026-12-30","latest_snapshot":"today.json","latest_valid_node":"close"}
    d=sample_discovery()
    write(tmp_path,"formal_discovery_current",d)
    write(tmp_path,"decision_context",compact_decision({"current":current,"formal_etf_discovery":d}))
    assert validate_context_references(tmp_path,current)==[]
    d["discovery"]["research_trace"]["objects"][0]["evidence"]["price"]=99
    write(tmp_path,"formal_discovery_current",d)
    assert "content mismatch" in validate_context_references(tmp_path,current)[0]

def test_owner_checker_reads_actual_shell_stage():
    from scripts.check_production_mutation_protocol import _workflow_may_stage
    assert _workflow_may_stage('git add -- \\\n data/state/a.json', 'data/state/a.json')
    assert _workflow_may_stage('publish_paths=(\n data/state/a.json \\\n)\ngit add -- "${publish_paths[@]}"', 'data/state/a.json')
    assert not _workflow_may_stage('unused=(\n data/state/a.json\n)\ngit add -- data/state/b.json', 'data/state/a.json')

# The production ordinary PR workflow uses unittest (stdlib), not pytest.
import tempfile
import unittest

class ContextReadProjectionTests(unittest.TestCase):
    def run_fixture(self,fn):
        with tempfile.TemporaryDirectory() as tmp:
            fn(Path(tmp))
    def test_mirror_recovery(self):self.run_fixture(test_mirror_repair_and_stale_request_never_read_back)
    def test_compact_discovery(self):test_compact_safe_only_verified_and_preserve_formal_fields()
    def test_pulse_dedup(self):test_duplicate_pulse_only_if_exact_and_full_index_preserved()
    def test_point_in_time(self):self.run_fixture(test_path_excludes_post_current_capture)
    def test_relative_research(self):self.run_fixture(test_relative_research_requires_same_snapshot_and_delta)
    def test_reference_validation(self):self.run_fixture(test_exact_compact_reference_validation)
    def test_registered_stage(self):test_owner_checker_reads_actual_shell_stage()
