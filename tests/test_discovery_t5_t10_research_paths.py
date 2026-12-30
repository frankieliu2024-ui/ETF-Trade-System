import copy
import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from scripts import formal_etf_opportunity_discovery as d
from scripts import state_manager
from scripts.pulse_history import merge_discovery_history_cache

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "tests/replay/discovery_20261230_t5_t10_fixture.json").read_text())
TECH = ("562570", "560850", "562920", "159613")


def replay_row(code):
    sample = FIXTURE["samples"][code]
    bar, previous = sample["anchor_bar"], sample["history"][-1]
    # Session-close bar replay, not a claim of original provider timestamp.
    return {"code": code, "name": sample["name"], "price": bar["close"],
            "market_id": 1 if code.startswith("5") else 0, "prev_close": previous["close"],
            "amount": bar["amount"], "volume": bar["volume"], "low": bar["low"],
            "high": bar["high"], "open": bar["open"], "change_pct": (bar["close"]/previous["close"]-1)*100,
            "return_60d_pct": None, "provider_timestamp": sample["anchor"]+"T15:00:00+08:00",
            "_discovery_quote_time": {"status": "DIRECTIONAL_ELIGIBLE", "effective_market_time_beijing": sample["anchor"]+"T15:00:00+08:00"}}


class DiscoveryResearchTests(TestCase):
    def test_actual_four_t5_samples_are_independent_early_not_buy(self):
        day = "2026-12-23"
        rows = [replay_row(c) for c in TECH]
        histories = {c: FIXTURE["samples"][c]["history"] for c in TECH}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            cal = root / "config/market/a_share_trading_calendar_2026.json"
            cal.parent.mkdir(parents=True)
            cal.write_bytes((ROOT / "config/market/a_share_trading_calendar_2026.json").read_bytes())
            result = d.discover_formal_candidates(root, market_date=day,
                required_history_end_date="2026-12-22", managed_codes=set(), spot_rows=rows,
                history_by_code=histories, quote_snapshot={"market_date":day,"node":"close","captured_at_beijing":day+"T15:00:00+08:00"})
        self.assertEqual(result["history_attempted_count"], 0)  # legal caches do not take provider seats
        self.assertEqual(result["opportunity_history_success_budget"], d.ACTIVE_RETURN_NETWORK_ATTEMPTS)
        trace = {r["code"]: r for r in result["research_trace"]["objects"]}
        self.assertEqual(set(trace), set(TECH))
        self.assertTrue(all(r["validated"] and r["paths"] for r in trace.values()))
        # 560850 traded only ~3.69m; remains researchable, not a buy gate.
        self.assertTrue(trace["560850"]["validated"])
        self.assertTrue({"562570", "159613"} <= {r["code"] for r in result["candidates"]})
        for item in result["candidates"]:
            self.assertEqual(item["recommendation_status"], "DISCOVERY_EVIDENCE_ONLY")
            self.assertNotIn("candidate_selection_tier", item)
            self.assertTrue(item["path_evidence"])
            self.assertIsNone(item.get("default_recommendation"))
            self.assertFalse(item["trial_confirm_permission"])
            self.assertFalse(item["decision_output_generated"])
            self.assertIsNone(item["discovery_spot"]["return_60d_pct"])
            self.assertLess(item["completed_session_features"]["returns_pct"]["60"], 0)
            self.assertGreater(item["completed_session_features"]["returns_pct"]["20"], 0)

    def test_prior_cache_lead_real_159613_is_not_current_history(self):
        raw = replay_row("159613")
        dates = d._pullback_history_dates(ROOT, "2026-12-23","2026-12-22")
        stale = FIXTURE["samples"]["159613"]["dated_history"]
        self.assertEqual(d._pit_feature_history(raw,(stale,),dates), raw)
        row = d._dated_repair_lead(raw,stale,dates)
        self.assertEqual(row["_dated_repair_lead"]["as_of"],"2026-12-18")
        self.assertNotIn("_pit_completed_features",row)
        self.assertIn("HISTORICAL_REPAIR_LEAD", d._information_classes(row,-1.0))
        self.assertIsNone(d._effective_completed_r60(row))
        self.assertIsNone(d._research_pullback_evidence(row,-1.0))

    def test_actual_positive_completed_60d_fallback_not_raw_quote(self):
        raw = replay_row("159307")
        history = FIXTURE["samples"]["159307"]["history"]
        dates = d._pullback_history_dates(ROOT,"2026-12-29","2026-12-28")
        row = d._pit_feature_history(raw,(history,),dates)
        self.assertIsNone(row["return_60d_pct"])
        self.assertEqual(d._effective_completed_r60(row),row["_pit_completed_features"]["returns_pct"]["60"])
        self.assertIsNotNone(d._effective_completed_r60(row))
        self.assertIsNotNone(row["_pit_completed_features"]["returns_pct"]["10"])
        bad = copy.deepcopy(history); bad[-1]["close"] *= 1.01
        self.assertNotIn("_pit_completed_features",d._pit_feature_history(raw,(bad,),dates))
        bad = copy.deepcopy(history); bad[-2]["_provider"] = "other"
        self.assertNotIn("_pit_completed_features",d._pit_feature_history(raw,(bad,),dates))

    def test_t10_stabilization_is_validation_lead_not_guaranteed_admission(self):
        raw = replay_row("159281")
        history = FIXTURE["samples"]["159281"]["history"]
        dates = d._pullback_history_dates(ROOT,"2026-12-16","2026-12-15")
        row = d._pit_feature_history(raw,(history,),dates)
        # Conditional relative feedback comparison, not the unretained actual broad median.
        proof = d._research_pullback_evidence(row, raw["change_pct"]-.1)
        self.assertEqual(proof["path"],"WEAK_REPAIR_STABILIZATION")
        self.assertEqual(proof["status"],"VALIDATION_LEAD_ONLY")
        self.assertIsNone(d._research_pullback_evidence(row, raw["change_pct"]+.1))
        self.assertIsNone(d._research_pullback_evidence({**row,"low":row["low"]*.8}, -10))

    def test_actual_close_core_row_replay_requires_direct_source_and_time(self):
        snap = FIXTURE["close_snapshot"]
        row = snap["rows"][0]
        receipt = "2026-12-30T15:07:43+08:00"  # simulated broad batch receipt within observed run
        broad = {"code":row["symbol"],"market_id":0,"price":row["close"],"provider_timestamp":row["provider_timestamp_ms"],
                 "provider_symbol":row["provider_symbol"],"broad_quote_source":"TENCENT_QQ",
                 "broad_provider_observed_at_beijing":receipt,"tradable":True,"trading_status":"TRADING",
                 **{k:row[k] for k in ("open","high","low","volume","amount","prev_close")}}
        observed = datetime.fromisoformat(receipt)
        proof = d._discovery_quote_time_evidence(broad,"2026-12-30",snap,observed)
        self.assertEqual(proof["reason"],"DIRECT_TENCENT_SESSION_CLOSE_REFERENCE")
        self.assertEqual(proof["effective_market_time_beijing"],"2026-12-30T15:00:00+08:00")
        self.assertNotEqual(proof["provider_observed_quote_time_beijing"],proof["effective_market_time_beijing"])
        self.assertEqual(d._discovery_quote_time_evidence({**broad,"provider_symbol":"sz999999"},"2026-12-30",snap,observed)["status"],"REFERENCE_ONLY")
        self.assertEqual(d._discovery_quote_time_evidence({**broad,"broad_provider_observed_at_beijing":"2026-12-30T16:00:00+08:00"},"2026-12-30",snap,observed+timedelta(hours=1))["status"],"REFERENCE_ONLY")
        reference = d._broad_close_reference([{**broad,"_discovery_quote_time":proof}], snap, "2026-12-30")
        self.assertEqual(len(reference["bars"]),1)
        self.assertEqual(reference["bars"]["159307"]["close"],row["close"])

    def test_identity_failure_rehydrates_only_old_identities_and_stays_partial(self):
        day = "2026-12-30"
        identities = [{"code":str(510000+i),"market_id":1,"name":f"ETF{i}"} for i in range(100)]
        catalog = d._identity_catalog(identities,day)
        quotes = [{"code":"510000","price":1.0}]
        with patch.object(d,"fetch_hithink_etf_master",side_effect=TimeoutError("actual fixture handshake")),patch.object(
            d,"_hydrate_tencent_identities",return_value=(quotes,{"requested_identity_count":100,"tencent_quote_count":1,"tencent_failed_batch_count":0})) as hydrate:
            rows,meta=d.fetch_reconciled_broad_etf_spot(day,catalog)
        self.assertEqual(rows,quotes)
        self.assertTrue(meta["fallback_used"])
        self.assertEqual(meta["identity_catalog_status"],"PREVIOUS_IDENTITY_ONLY")
        self.assertEqual(hydrate.call_args.args[0],catalog["identities"])
        self.assertNotIn("price",catalog["identities"][0])

    def test_cold_start_uses_supplemental_identity_never_its_price(self):
        old_quote = {"code":"510001","name":"ETF","market_id":1,"price":99.0}
        current_quote = {"code":"510001","price":1.0}
        with patch.object(d,"fetch_hithink_etf_master",side_effect=TimeoutError("primary unavailable")), patch.object(
            d,"fetch_broad_etf_spot",return_value=[old_quote]), patch.object(d,"_hydrate_tencent_identities",
            return_value=([current_quote],{"requested_identity_count":1,"tencent_quote_count":1,"tencent_failed_batch_count":0})) as hydrate:
            rows,meta=d.fetch_reconciled_broad_etf_spot("2026-12-30")
        self.assertEqual(rows,[current_quote])
        self.assertNotIn("price", hydrate.call_args.args[0][0])
        self.assertEqual(meta["identity_catalog_status"],"SUPPLEMENTAL_IDENTITY_ONLY")
        self.assertIsNone(meta["identity_catalog"])

    def test_late_close_reference_requires_exact_retained_fields(self):
        snap=copy.deepcopy(FIXTURE["close_snapshot"])
        source=snap["rows"][0]
        row={"code":source["symbol"],"market_id":0,"provider_symbol":source["provider_symbol"],"broad_quote_source":"TENCENT_QQ",
             "provider_timestamp":source["provider_timestamp_ms"],"tradable":True,"price":source["close"],
             **{k:source[k] for k in ("open","high","low","volume","amount","prev_close")}}
        snap["market_phase"]="OUTSIDE_SESSION"
        snap["captured_at_beijing"]="2026-12-30T17:00:00+08:00"
        stamp=datetime.fromisoformat(snap["captured_at_beijing"])
        self.assertEqual(d._discovery_quote_time_evidence(row,"2026-12-30",snap,stamp)["status"],"REFERENCE_ONLY")
        ref={**{k:row[k] for k in ("open","high","low","volume","amount","prev_close")},
             "close":row["price"],"date":"2026-12-30","_provider":"tencent_qq_verified_close_reference",
             "effective_market_time_beijing":"2026-12-30T15:00:00+08:00"}
        row["_retained_same_day_close_reference"]=ref
        self.assertEqual(d._discovery_quote_time_evidence(row,"2026-12-30",snap,stamp)["reason"],"RETAINED_VERIFIED_COMPLETED_CLOSE_REFERENCE")
        self.assertEqual(d._discovery_quote_time_evidence({**row,"price":row["price"]+.001},"2026-12-30",snap,stamp)["status"],"REFERENCE_ONLY")

    def test_unavailable_and_partial_are_not_full_analysis_ready(self):
        for status,coverage,ready in (("DEGRADED","UNAVAILABLE",False),("DEGRADED","PARTIAL",False),("READY","COMPLETE",True)):
            dsc={"status":status,"coverage_status":coverage,"generated_at_beijing":"t","latest_snapshot":"s","candidates":[]}
            ranking=state_manager._extend_capital_comparison_with_discovery({},dsc)
            result=state_manager._discovery_batch_readiness(dsc,ranking)
            self.assertEqual(result["status"],"ALIGNED")
            self.assertEqual(result["analysis_ready"],ready)
            self.assertEqual(ranking["formal_discovery_ingress_status"],"COMPLETE_NO_CANDIDATES" if ready else "DISCOVERY_UNAVAILABLE")

    def test_lightweight_close_cache_is_not_full_history_and_rebase_keeps_it(self):
        with TemporaryDirectory() as directory:
            root=Path(directory)
            day="2026-12-30"
            packet={"market_date":day,"source":"TENCENT_QQ","source_snapshot_digest":"test","bars":{"159307":{"date":day,"close":1,"_provider":"tencent_qq_verified_close_reference","effective_market_time_beijing":day+"T15:00:00+08:00"}}}
            d.persist_discovery_history_snapshot(root,day,{},packet)
            d.persist_discovery_history_snapshot(root,day,{})
            self.assertEqual(d.load_discovery_history_snapshot(root,day),{})
            bars,_=d._load_broad_close_history(root,[day])
            self.assertEqual(bars["159307"][0]["close"],1)
            path=d._history_snapshot_path(root,day);incoming=root/"incoming.json"
            incoming.write_text(json.dumps({"market_date":day,"histories":{"x":[{"date":day}]}}))
            merge_discovery_history_cache(path,incoming)
            self.assertEqual(json.loads(path.read_text())["broad_close_reference"],packet)

    def test_real_provider_adapter_volume_reaches_broad_close_gate_and_late_corroboration(self):
        snap=copy.deepcopy(FIXTURE["close_snapshot"])
        core=snap["rows"][0]
        quote={"name":core["provider_name"],"last_price":core["close"],"prev_price":core["prev_close"],
               "price_change_ratio_pct":core["change_pct"],"turnover":core["amount"],"volume":core["volume"],
               "open_price":core["open"],"high_price":core["high"],"low_price":core["low"],
               "provider_timestamp_ms":core["provider_timestamp_ms"],"provider_symbol":core["provider_symbol"],
               "trading_status":core["trading_status"],"tradable":core["tradable"]}
        identity={"code":core["symbol"],"name":core["provider_name"],"market_id":0}
        row=d._tencent_spot_row(identity,quote)
        self.assertEqual(row["volume"],core["volume"])
        row["broad_provider_observed_at_beijing"]="2026-12-30T15:07:43+08:00"
        observed=datetime.fromisoformat(row["broad_provider_observed_at_beijing"])
        self.assertEqual(d._discovery_quote_time_evidence(row,"2026-12-30",snap,observed)["reason"],
                         "DIRECT_TENCENT_SESSION_CLOSE_REFERENCE")
        # Simulated late rerun of the same verified core close. The exact
        # raw adapter fields corroborate source semantics, not a new trade.
        snap["market_phase"]="OUTSIDE_SESSION"
        snap["captured_at_beijing"]="2026-12-30T16:30:00+08:00"
        row["broad_provider_observed_at_beijing"]="2026-12-30T16:30:05+08:00"
        observed=datetime.fromisoformat(row["broad_provider_observed_at_beijing"])
        corroboration=d._corroborate_broad_close_source([row],[core],snap)
        self.assertTrue(corroboration["confirmed"])
        self.assertEqual(corroboration["matched"],1)
        row["_broad_close_source_corroboration"]=corroboration
        proof=d._discovery_quote_time_evidence(row,"2026-12-30",snap,observed)
        self.assertEqual(proof["reason"],"DIRECT_TENCENT_CORROBORATED_LATE_CLOSE_REFERENCE")
        self.assertEqual(proof["effective_market_time_beijing"],"2026-12-30T15:00:00+08:00")
        self.assertNotEqual(proof["provider_observed_quote_time_beijing"],proof["effective_market_time_beijing"])
        self.assertEqual(d._discovery_quote_time_evidence({**row,"volume":None},"2026-12-30",snap,observed)["status"],"REFERENCE_ONLY")
        self.assertFalse(d._corroborate_broad_close_source([{**row,"amount":row["amount"]+1}],[core],snap)["confirmed"])
        packet=d._broad_close_reference([{**row,"_discovery_quote_time":proof}],snap,"2026-12-30")
        self.assertEqual(packet["bars"][core["symbol"]]["volume"],core["volume"])

    def test_real_admitted_holding_never_enters_new_candidates(self):
        day="2026-12-23"
        rows=[replay_row(c) for c in TECH]
        histories={c:FIXTURE["samples"][c]["history"] for c in TECH}
        with TemporaryDirectory() as directory:
            root=Path(directory)
            cal=root/"config/market/a_share_trading_calendar_2026.json"
            cal.parent.mkdir(parents=True)
            cal.write_bytes((ROOT/"config/market/a_share_trading_calendar_2026.json").read_bytes())
            result=d.discover_formal_candidates(root,market_date=day,required_history_end_date="2026-12-22",
                managed_codes={"562570"},held_codes={"562570"},spot_rows=rows,history_by_code=histories,
                quote_snapshot={"market_date":day,"node":"close","captured_at_beijing":day+"T15:00:00+08:00"})
        self.assertEqual(result["holding_history_success_budget"],1)
        self.assertEqual(result["opportunity_history_success_budget"],d.ACTIVE_RETURN_NETWORK_ATTEMPTS)
        self.assertEqual(result["opportunity_history_succeeded_count"],0)
        self.assertEqual(result["research_scan"]["local_history_ready_objects"],4)
        self.assertNotIn("562570",{x["code"] for x in result["candidates"]})
        self.assertIn("159613",{x["code"] for x in result["candidates"]})
        trace={x["code"]:x for x in result["research_trace"]["objects"]}
        self.assertTrue(trace["562570"]["is_holding"])
        self.assertTrue(trace["562570"]["paths"])
        holding=result["holding_reviews"][0]
        self.assertEqual(holding["code"],"562570")
        self.assertEqual(holding["evaluation_status"],"DISCOVERY_ADMITTED")
        self.assertIsNone(holding["candidate_selection_tier"])
        self.assertIsNone(holding["default_recommendation"])
        self.assertFalse(holding["trial_confirm_permission"])
        self.assertEqual(holding["sell_conclusion"],"NO_SELL_CONCLUSION")
        # Compatibility with actual older output shape: preserve source bytes
        # but exclude the held object when consuming candidate identity.
        legacy={"discovery":{"candidates":[holding,*result["candidates"]],"holding_reviews":[holding]}}
        self.assertEqual({x["code"] for x in state_manager.formal_discovery_candidates(legacy)},
                         {x["code"] for x in result["candidates"]})



ACTIVE_FIXTURE = json.loads((ROOT / "tests/replay/discovery_20261230_active_early_fixture.json").read_text())


def active_replay_row(code):
    sample = ACTIVE_FIXTURE["samples"][code]
    b = ACTIVE_FIXTURE["reference"]["bars"][code]
    stamp = b["provider_observed_quote_time_beijing"]
    return {"code": code, "name": sample["name"], "market_id": sample["market_id"],
            "price": b["close"], **{k: b[k] for k in ("open", "high", "low", "volume", "amount", "prev_close")},
            "change_pct": (b["close"] / b["prev_close"] - 1) * 100, "return_60d_pct": None,
            "provider_timestamp": stamp, "broad_provider_observed_at_beijing": stamp,
            "provider_symbol": ("sh" if sample["market_id"] == 1 else "sz") + code,
            "broad_quote_source": "TENCENT_QQ", "tradable": True}


class ActiveEarlyDiscoveryTests(TestCase):
    def enriched(self, code):
        row = active_replay_row(code)
        row["_discovery_quote_time"] = {"status": "DIRECTIONAL_ELIGIBLE"}
        dates = d._pullback_history_dates(ROOT, "2026-12-30", "2026-12-29")
        row = d._pit_feature_history(row, (ACTIVE_FIXTURE["samples"][code]["history"],), dates)
        row["_broad_return_median_pct"] = ACTIVE_FIXTURE["broad_median"]
        row["_discovery_information_classes"] = d._information_classes(row, ACTIVE_FIXTURE["broad_median"])
        return row

    def test_real_close_reclaim_is_early_trial_evaluation_not_automatic_buy(self):
        for code in ("510100", "561560"):
            row = self.enriched(code)
            history = ACTIVE_FIXTURE["samples"][code]["history"]
            audit = d._candidate_gate_audit(row, history, "2026-12-29")
            self.assertEqual(audit["gate_status"], "ACCEPTED_EARLY_OBSERVATION_INPUT")
            self.assertTrue(d._has_independent_candidate_basis(audit))
            self.assertEqual(audit["active_early_evidence"]["path"], "EARLY_FIRST_RECLAIM")
            self.assertTrue(audit["active_early_evidence"]["amount_recovered"])
            item = d._candidate(row, history, "2026-12-29")
            self.assertEqual(item["recommendation_status"], "EARLY_TRIAL_EVALUATION_REQUIRED")
            self.assertIsNone(item["default_recommendation"])
            self.assertFalse(item["trial_confirm_permission"])
            self.assertIsNone(item["trade_signal"])
            self.assertFalse(item["decision_output_generated"])
            self.assertGreaterEqual(row["price"], audit["active_early_evidence"]["previous_high"])
        # Exact real 561560 historical contraction is explicit, not erased.
        self.assertTrue(d._active_early_evidence(self.enriched("561560"))["historical_contraction"])

    def test_independent_early_rejects_bad_quote_low_product_or_missing_history(self):
        row = self.enriched("510100")
        for changed in (
            {**row, "_discovery_quote_time": {"status": "REFERENCE_ONLY"}},
            {**row, "low": row["_pit_completed_features"]["prior_5d_low"] * .99},
            {**row, "amount": d.MIN_AMOUNT - 1},
            {**row, "_product_evidence_guard": {"status": "LOCAL_PRICE_ONLY_UNDERLYING_UNCONFIRMED"}},
            {**row, "_pit_completed_features": {}},
            {**row, "_broad_return_median_pct": row["change_pct"] + .1},
            {**row, "price": row["_pit_completed_features"]["prior_session_high"] - .001},
        ):
            self.assertIsNone(d._active_early_evidence(changed))

    def test_existing_two_real_candidates_keep_full_route_and_compression_is_not_new_trend(self):
        for code in ("513910", "561580"):
            row = self.enriched(code)
            audit = d._candidate_gate_audit(row, ACTIVE_FIXTURE["samples"][code]["history"], "2026-12-29")
            self.assertEqual(audit["gate_status"], "ACCEPTED_FULL_HISTORY_CANDIDATE")
            self.assertIn("PERSISTENT_TREND", audit["state_confirmation"])
        for code in ("159207", "515450"):
            row = self.enriched(code)
            self.assertEqual(d._active_early_evidence(row)["path"], "EARLY_COMPRESSION_BREAKOUT")
            audit = d._candidate_gate_audit(row, ACTIVE_FIXTURE["samples"][code]["history"], "2026-12-29")
            self.assertEqual(audit["gate_status"], "ACCEPTED_FULL_HISTORY_CANDIDATE")

    def test_actual_close_full_producer_and_master_projection(self):
        # Exact archived close and history. The replay cutoff is simulated
        # after the observed quotes; no current/executable price is implied.
        day = ACTIVE_FIXTURE["market_date"]
        rows = [active_replay_row(code) for code in ACTIVE_FIXTURE["samples"]]
        histories = {c: v["history"] for c, v in ACTIVE_FIXTURE["samples"].items()}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            cal = root / "config/market/a_share_trading_calendar_2026.json"
            cal.parent.mkdir(parents=True)
            cal.write_bytes((ROOT / "config/market/a_share_trading_calendar_2026.json").read_bytes())
            target = root / "data/market/discovery_history/2026-12-30.json"
            target.parent.mkdir(parents=True)
            target.write_text(json.dumps({"broad_close_reference": ACTIVE_FIXTURE["reference"]}))
            snap = root / "data/market/snapshots/2026-12-30_154310.json"
            snap.parent.mkdir(parents=True)
            snap.write_text(json.dumps(ACTIVE_FIXTURE["snapshot"], ensure_ascii=False))
            context = {**ACTIVE_FIXTURE["snapshot"], "captured_at_beijing": day + "T15:44:00+08:00"}
            with patch.object(d, "_broad_return_median", return_value=ACTIVE_FIXTURE["broad_median"]):
                result = d.discover_formal_candidates(root, market_date=day,
                    required_history_end_date="2026-12-29", managed_codes=set(), held_codes={"159307"},
                    spot_rows=rows, history_by_code=histories, quote_snapshot=context)
        items = {c["code"]: c for c in result["candidates"]}
        trace={x["code"]:x for x in result["research_trace"]["objects"]}
        for code in ("510100", "561560", "513910", "561580"):
            self.assertTrue(trace[code]["validated"])
            self.assertTrue(trace[code]["paths"])
            self.assertEqual(trace[code]["quote_time_evidence"]["effective_market_time_beijing"],
                             day + "T15:00:00+08:00")
        for item in items.values():
            self.assertEqual(item["recommendation_status"], "DISCOVERY_EVIDENCE_ONLY")
            self.assertNotIn("candidate_selection_tier",item)
            self.assertTrue(item["path_evidence"])
            self.assertFalse(item["trial_confirm_permission"])
        self.assertNotIn("159307", items)
        self.assertEqual(result["holding_reviews"][0]["code"], "159307")
        projection = state_manager._extend_capital_comparison_with_discovery({}, result)
        inputs = {r["code"]: r for r in projection["observation_eligibility_inputs"]}
        self.assertEqual(set(inputs),set(items))
        for item in inputs.values():
            self.assertNotIn("early_trial_evaluation_required",item)
            self.assertEqual(item["formal_opportunity_qualification"],"PENDING_MASTER_DECISION")
            self.assertIn("MASTER", item["action_boundary"])
        self.assertNotIn("159307", inputs)

    def test_extension_only_unattempted_independent_and_max_six_no_base_displacement(self):
        # Synthetic identities on real bars test allocation invariants, not real market candidates.
        base = [{**self.enriched("513910"), "code": f"B{i}", "name": f"基础{i}ETF"}
                for i in range(12)]
        early = [{**self.enriched("510100"), "code": f"E{i}", "name": f"早期{i}ETF"}
                 for i in range(8)]
        duplicate = {**early[0], "code": "DUP", "name": "基础0ETF"}
        stale = {**early[0], "code": "STALE", "name": "失效ETF", "_discovery_quote_time": {"status": "REFERENCE_ONLY"}}
        queue, picked = d._select_active_early_extension(base + [stale, duplicate] + early, 12, 0)
        self.assertEqual([r["code"] for r in queue[:12]], [r["code"] for r in base])
        self.assertEqual([r["code"] for r in picked], [f"E{i}" for i in range(6)])
        self.assertEqual(len({r["code"] for r in queue}), len(queue))
        self.assertEqual([r["_queue_position"] for r in queue], list(range(1, len(queue)+1)))
        self.assertTrue(all(r["_active_early_extension"] for r in picked))

    def test_real_cached_history_scan_not_limited_by_provider_seats(self):
        # Synthetic identities and a forced initial ordering exercise the real
        # producer loop; the quote/history bars themselves are archived samples.
        day = ACTIVE_FIXTURE["market_date"]
        rows, histories = [], {}
        for i in range(12):
            source = "513910" if i < 2 else "510100"
            row = active_replay_row(source)
            row.update(code=f"BASE{i:02d}", name=f"基础{i}ETF")
            if i >= 2:
                row.update(price=row["prev_close"] * .99, low=2.80, open=row["prev_close"], change_pct=-1.0)
            rows.append(row)
            histories[row["code"]] = ACTIVE_FIXTURE["samples"][source]["history"]
        for i in range(8):
            row = active_replay_row("510100")
            row.update(code=f"EARLY{i:02d}", name=f"早期{i}ETF")
            rows.append(row)
            histories[row["code"]] = ACTIVE_FIXTURE["samples"]["510100"]["history"]
        row = active_replay_row("159307")
        rows.append(row); histories[row["code"]] = ACTIVE_FIXTURE["samples"]["159307"]["history"]
        original_prefilter = d._bounded_prefilter
        def prescribed_order(*args, **kwargs):
            result = sorted(original_prefilter(*args, **kwargs), key=lambda r: r["code"])
            for i, row in enumerate(result, 1):
                row["_queue_position"] = i; row["_unified_opportunity_rank"] = i
            return result
        with TemporaryDirectory() as directory:
            root = Path(directory)
            cal = root / "config/market/a_share_trading_calendar_2026.json"
            cal.parent.mkdir(parents=True)
            cal.write_bytes((ROOT / "config/market/a_share_trading_calendar_2026.json").read_bytes())
            with patch.object(d, "_bounded_prefilter", side_effect=prescribed_order), patch.object(
                d, "_discovery_quote_time_evidence", return_value={"status": "DIRECTIONAL_ELIGIBLE", "effective_market_time_beijing":day+"T15:00:00+08:00"}), patch.object(
                d, "_broad_return_median", return_value=ACTIVE_FIXTURE["broad_median"]):
                result = d.discover_formal_candidates(root, market_date=day,
                    required_history_end_date="2026-12-29", managed_codes=set(), held_codes={"159307"},
                    spot_rows=rows, history_by_code=histories,
                    quote_snapshot={"market_date": day, "node": "close", "captured_at_beijing": day+"T15:44:00+08:00"})
        self.assertEqual(result["opportunity_history_success_budget"],d.ACTIVE_RETURN_NETWORK_ATTEMPTS)
        self.assertEqual(result["opportunity_history_succeeded_count"],0)
        self.assertEqual(result["holding_history_success_budget"],1)
        self.assertEqual(result["history_attempted_count"],1)
        self.assertEqual(result["research_scan"]["local_history_ready_objects"],21)
        self.assertEqual(result["research_scan"]["nonholding_local_history_ready_objects"],20)
        trace={r["code"]:r for r in result["research_trace"]["objects"]}
        self.assertTrue(all(trace[f"EARLY{i:02d}"]["validated"] for i in range(8)))
        self.assertNotIn("159307",{r["code"] for r in result["candidates"]})
        self.assertEqual(result["active_early_validation_extension"]["selected_codes"],[])



class DiscoverySelfMaintenanceTests(TestCase):
    def setUp(self):
        from scripts import discovery_history_maintenance as m
        self.m=m
        self.tmp=TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        cal=self.root/"config/market/a_share_trading_calendar_2026.json"
        cal.parent.mkdir(parents=True)
        cal.write_bytes((ROOT/"config/market/a_share_trading_calendar_2026.json").read_bytes())
        p=self.root/"data/market/snapshots/2026-12-30_154310.json"
        p.parent.mkdir(parents=True)
        p.write_text(json.dumps(ACTIVE_FIXTURE["snapshot"],ensure_ascii=False))
        self.day="2026-12-30"
        self.packet=ACTIVE_FIXTURE["reference"]
        self.hist={c:v["history"] for c,v in ACTIVE_FIXTURE["samples"].items()}
        self.m.write_archive(self.root,self.day,{"market_date":self.day,"histories":self.hist,"broad_close_reference":self.packet})
        self.days=self.m.sessions(self.root)

    def test_actual_close_next_day_bridge_is_price_only_and_detects_gap(self):
        dates=d._pullback_history_dates(self.root,"2026-12-31","2026-12-30")
        seeds,packets,full=self.m.load_rolling_inputs(self.root,"2026-12-31",dates)
        self.assertEqual(len(packets[self.day]["bars"]),len(self.packet["bars"]))
        for code in ("510100","561560","516570") if "516570" in self.hist else ("510100","561560"):
            b=self.packet["bars"][code]
            # This is a *simulation* of a next-session prev_close; no new price.
            row={**active_replay_row(code),"prev_close":b["close"],"_discovery_quote_time":{"status":"DIRECTIONAL_ELIGIBLE"}}
            out=d._apply_price_bridge(row,seeds[code],packets,dates)
            proof=out["_pit_completed_features"]
            self.assertEqual(proof["status"],"CONFIRMED_PRICE_ONLY")
            self.assertEqual(proof["end_date"],self.day)
            self.assertEqual(proof["sample_count"],65)
            self.assertIsNotNone(d._effective_completed_r60(out))
            self.assertNotIn("volume_amount_trend",proof)
            self.assertIsNone(d._active_early_evidence(out,0))
            self.assertNotIn("_pit_completed_features",d._apply_price_bridge({**row,"prev_close":b["close"]+.01},seeds[code],packets,dates))
            self.assertNotIn("_pit_completed_features",d._apply_price_bridge(row,seeds[code],{},dates))
        # An actual old archive must be verified against its source digest.
        bad={**self.packet,"source_snapshot_digest":"incorrect"}
        self.assertEqual(self.m.verified_packet(self.root,self.day,bad),{})

    def test_incremental_same_provider_overlap_and_no_missing_bar(self):
        seed=self.hist["510100"]; last=seed[-1]
        b=self.packet["bars"]["510100"]
        # Simulated same-provider later data, not a claim of observed Hithink bar.
        next_bar={k:b[k] for k in ("date","open","high","low","close","volume","amount")}
        next_bar["_provider"]=last["_provider"]
        dates=d._pullback_history_dates(self.root,"2026-12-31","2026-12-30")
        merged=self.m.merge_incremental(seed,[last,next_bar],dates,b["close"])
        self.assertEqual(len(merged),65)
        self.assertEqual(merged[-1]["date"],self.day)
        self.assertEqual(self.m.merge_incremental(seed,[{**last,"close":last["close"]+.001},next_bar],dates,b["close"]),[])
        self.assertEqual(self.m.merge_incremental(seed,[next_bar],dates,b["close"]),[])
        self.assertEqual(self.m.merge_incremental(seed,[last,{**next_bar,"_provider":"another"}],dates,b["close"]),[])

    def signal_artifact(self,stamp="2026-12-30T15:44:00+08:00"):
        row=ActiveEarlyDiscoveryTests().enriched("510100")
        item=d._candidate(row,self.hist["510100"],"2026-12-29")
        item["candidate_selection_tier"]="EARLY"
        item["discovery_spot"]["quote_time_evidence"]={"status":"DIRECTIONAL_ELIGIBLE",
            "effective_market_time_beijing":self.day+"T15:00:00+08:00"}
        return {"market_date":self.day,"latest_snapshot":"data/market/snapshots/2026-12-30_154310.json",
                "source_snapshot_identity":self.packet["source_snapshot_digest"],"generated_at_beijing":stamp,
                "discovery":{"candidates":[item]}}

    def synthetic_close(self,day,previous,price):
        # Future trading dates are synthetic regression evidence only.
        snap={"market_date":day,"node":"close","quality_status":"PASS",
              "effective_market_time_beijing":day+"T15:00:00+08:00","captured_at_beijing":day+"T15:03:00+08:00"}
        p=self.root/"data/market/snapshots"/f"{day}_150300.json"
        p.write_text(json.dumps(snap))
        bar={"date":day,"open":previous,"close":price,"low":min(previous,price)*.99,"high":max(previous,price)*1.01,
             "prev_close":previous,"volume":1e6,"amount":1e7,"_provider":"tencent_qq_verified_close_reference",
             "effective_market_time_beijing":day+"T15:00:00+08:00"}
        packet={"market_date":day,"source":"TENCENT_QQ","source_snapshot_digest":self.m.digest(snap),
                "source_snapshot_as_of_beijing":snap["captured_at_beijing"],"bars":{"510100":bar}}
        payload=self.m.archive(self.root,day) or {"market_date":day,"histories":{}}
        payload["broad_close_reference"]=packet
        self.m.write_archive(self.root,day,payload)

    def test_first_seen_survives_producer_rewrite_rebase_and_cross_year_t5_t10(self):
        artifact=self.signal_artifact()
        self.assertEqual(self.m.record_first_seen(self.root,artifact),1)
        self.m.record_first_seen(self.root,self.signal_artifact("2026-12-30T15:50:00+08:00"))
        p=self.m.archive(self.root,self.day)
        key="510100:EARLY_FIRST_RECLAIM"
        self.assertEqual(p["research_first_seen"][key]["formed_at_beijing"],artifact["generated_at_beijing"])
        # Ordinary provider cache rewrite must not erase research history.
        d.persist_discovery_history_snapshot(self.root,self.day,self.hist,self.packet)
        self.assertIn(key,self.m.archive(self.root,self.day)["research_first_seen"])
        pos=self.days.index(self.day); future=self.days[pos+1:pos+11]
        self.assertEqual(future[0],"2026-12-31")
        self.assertEqual(future[1],"2027-01-04")
        self.assertEqual(future[4],"2027-01-07")
        self.assertEqual(future[9],"2027-01-14")
        prev=self.packet["bars"]["510100"]["close"]
        for j,day in enumerate(future):
            price=round(prev*1.005,6)
            if j!=2: self.synthetic_close(day,prev,price)
            if j==2: gap=(day,prev,price)
            prev=price
        self.m.observation_outcomes(self.root,future[3])
        self.assertNotIn("research_outcomes",self.m.archive(self.root,self.day))
        self.m.observation_outcomes(self.root,future[4])
        p=self.m.archive(self.root,self.day)
        self.assertEqual(p["research_outcomes"][key+":T+5"]["status"],"PENDING_EVIDENCE")
        self.assertIn(gap[0],p["research_outcomes"][key+":T+5"]["missing_or_discontinuous_dates"])
        self.synthetic_close(*gap)
        self.m.observation_outcomes(self.root,future[9])
        p=self.m.archive(self.root,self.day)
        for n in (5,10):
            v=p["research_outcomes"][key+f":T+{n}"]
            self.assertEqual(v["status"],"OBSERVED")
            self.assertEqual(v["target_market_date"],future[n-1])
            self.assertEqual(v["relative_rank"],1)
            self.assertEqual(v["rank_coverage_count"],1)
            self.assertGreater(v["anchor_close_return_pct"],0)
        cached=self.root/"retry.json";stale=dict(p)
        stale["research_outcomes"]={key+":T+5":{**p["research_outcomes"][key+":T+5"],"status":"PENDING_EVIDENCE"}}
        stale["research_first_seen"]={key:{**p["research_first_seen"][key],"formed_at_beijing":"2026-12-30T15:55:00+08:00"}}
        cached.write_text(json.dumps(stale));merge_discovery_history_cache(self.m.daily_path(self.root,self.day),cached)
        latest=self.m.archive(self.root,self.day)
        self.assertEqual(latest["research_outcomes"][key+":T+5"]["status"],"OBSERVED")
        self.assertEqual(latest["research_first_seen"][key]["formed_at_beijing"],artifact["generated_at_beijing"])

    def test_independent_backlog_warmup_stops_when_covered_and_keeps_today_cache(self):
        dates=d._pullback_history_dates(self.root,"2026-12-30","2026-12-29")
        # Synthetic identities are used solely to prove the warmup budget.
        rows=[]
        for i in range(4):
            r=active_replay_row("510100");r["code"]=f"warm{i}";r["_discovery_quote_time"]={"status":"DIRECTIONAL_ELIGIBLE"};rows.append(r)
        node={"warm0":self.hist["510100"]}
        with patch.object(d,"_repair_provider_history",return_value=(self.hist["510100"],"HITHINK_TEST_BOUNDED_REPAIR")) as fetch:
            receipts,audit=d._warm_price_history_backlog(self.root,self.day,"live",rows,{}, {},dates,"2026-12-29",node,0,already_attempted={"warm1"})
            self.assertEqual(audit["attempted"],2)
            self.assertEqual(audit["confirmed"],2)
            self.assertEqual(audit["previously_attempted_this_node"],1)
            self.assertEqual(set(receipts),{"warm2","warm3"})
            self.assertEqual(fetch.call_count,2)
            node["warm1"]=self.hist["510100"]
            _,again=d._warm_price_history_backlog(self.root,self.day,"live",rows,{}, {},dates,"2026-12-29",node,0)
            self.assertEqual(again["attempted"],0)
            self.assertEqual(fetch.call_count,2)
        d.persist_discovery_history_snapshot(self.root,self.day,node,self.packet,receipts)
        self.assertEqual(self.m.archive(self.root,self.day)["maintenance_attempts"]["warm2"]["status"],"CONFIRMED")
        self.assertIn("510100",self.m.archive(self.root,self.day)["histories"])

    def test_controlled_long_pullback_can_be_below_positive_broad_median(self):
        # Synthetic normal pullback on actual positive history. Remains
        # independently supported by prior low and current closing position.
        row=ActiveEarlyDiscoveryTests().enriched("513910")
        p=row["_pit_completed_features"];prior=p["prior_5d_low"]
        prev=row["prev_close"];price=prev*.999
        row.update(price=price,high=price+.001,open=price-.001,low=price-.002,change_pct=-.1,
                   _broad_return_median_pct=.2)
        self.assertGreaterEqual(row["low"],prior)
        proof=d._active_early_evidence(row)
        self.assertEqual(proof["path"],"EARLY_CONTROLLED_PULLBACK")
        self.assertLess(proof["current_relative_return_pct"],0)
        self.assertIsNone(d._active_early_evidence({**row,"low":prior*.99}))

    def test_missing_outcome_can_heal_from_whole_same_provider_series(self):
        self.m.record_first_seen(self.root,self.signal_artifact())
        pos=self.days.index(self.day);future=self.days[pos+1:pos+6]
        anchor=self.packet["bars"]["510100"]["close"]
        prev=anchor
        raw=[{"date":self.day,"close":anchor,"high":anchor*1.01,"low":anchor*.99,
              "_provider":"hithink_finance_history"}]
        for i,day in enumerate(future):
            price=round(prev*1.005,6)
            if i!=2:self.synthetic_close(day,prev,price)
            raw.append({"date":day,"close":price,"high":max(prev,price)*1.01,
                        "low":min(prev,price)*.99,"prev_close":prev,"_provider":"hithink_finance_history"})
            prev=price
        target=future[-1];key="510100:EARLY_FIRST_RECLAIM:T+5"
        self.m.observation_outcomes(self.root,target)
        self.assertEqual(self.m.archive(self.root,self.day)["research_outcomes"][key]["status"],"PENDING_EVIDENCE")
        # A later, actual-source-shaped whole-series fixture; same provider over
        # the full horizon with exact endpoint/overlap prices, no cross-source stitch.
        p=self.m.archive(self.root,target);p["histories"]={"510100":raw};self.m.write_archive(self.root,target,p)
        self.m.observation_outcomes(self.root,target)
        result=self.m.archive(self.root,self.day)["research_outcomes"][key]
        self.assertEqual(result["status"],"OBSERVED")
        self.assertEqual(result["outcome_evidence_mode"],"VALIDATED_WHOLE_PROVIDER_HISTORY")
        self.assertIsNone(result["relative_rank"])

    def test_bridged_65day_features_do_not_trigger_extra_marketwide_fetch(self):
        dates=d._pullback_history_dates(self.root,"2026-12-31","2026-12-30")
        seeds,packets,_=self.m.load_rolling_inputs(self.root,"2026-12-31",dates)
        rows=[]
        for code in ("510100","561560","159207"):
            r=active_replay_row(code)
            r["prev_close"]=self.packet["bars"][code]["close"]
            r["_discovery_quote_time"]={"status":"DIRECTIONAL_ELIGIBLE"}
            rows.append(d._apply_price_bridge(r,seeds[code],packets,dates))
        with patch.object(d,"_repair_provider_history") as repair:
            attempts,audit=d._warm_price_history_backlog(self.root,"2026-12-31","live",rows,seeds,packets,dates,"2026-12-30",{},0)
            self.assertEqual(audit["eligible_ready_price_windows"],3)
            self.assertEqual(audit["attempted"],0)
            repair.assert_not_called()
        self.assertTrue(all(r["_pit_completed_features"]["status"]=="CONFIRMED_PRICE_ONLY" for r in rows))
        self.assertTrue(all(d._active_early_evidence(r,0) is None for r in rows))

    def test_same_end_verified_repair_can_replace_conflicting_seed_on_rebase(self):
        h=self.hist["510100"];prior=[dict(x) for x in h];prior[-1]["close"]+=.01
        p=self.m.archive(self.root,self.day);p["histories"]["510100"]=prior
        self.m.write_archive(self.root,self.day,p)
        receipt={"target_date":h[-1]["date"],"attempted_at_beijing":"2026-12-30T15:50:00+08:00",
                 "status":"CONFIRMED","reference_prev_close":h[-1]["close"],"history_digest":self.m.digest(h)}
        incoming={**p,"histories":{**p["histories"],"510100":h},"maintenance_attempts":{"510100":receipt}}
        f=self.root/"retry.json";f.write_text(json.dumps(incoming))
        merge_discovery_history_cache(self.m.daily_path(self.root,self.day),f)
        self.assertEqual(self.m.archive(self.root,self.day)["histories"]["510100"][-1]["close"],h[-1]["close"])
        d.persist_discovery_history_snapshot(self.root,self.day,{"510100":h[:-1]},self.packet)
        self.assertEqual(self.m.archive(self.root,self.day)["histories"]["510100"][-1]["date"],"2026-12-29")


class ParticipationAndPeerEvidenceTests(TestCase):
    def real_row(self, code):
        fixture = json.loads((ROOT / "tests/replay/discovery_20261230_participation_recovery_fixture.json").read_text())
        sample = fixture["samples"][code]
        bar = sample["bar"]
        row = {**bar, "name":sample["name"],"code":code,"price":bar["close"],
               "change_pct": (bar["close"]/bar["prev_close"]-1)*100,"broad_quote_source":"TENCENT_QQ",
               "_discovery_quote_time":{"status":"DIRECTIONAL_ELIGIBLE","effective_market_time_beijing":"2026-12-30T15:00:00+08:00"},
               "_broad_return_median_pct":ACTIVE_FIXTURE["broad_median"]}
        dates = d._pullback_history_dates(ROOT, "2026-12-30","2026-12-29")
        history = sample["history"]
        row = d._pit_feature_history(row,(history,),dates)
        row["_discovery_information_classes"] = d._information_classes(row,ACTIVE_FIXTURE["broad_median"])
        return row, history

    def test_actual_current_participation_recovery_not_historical_veto(self):
        for code, gate, recommendation in (
            ("159569", "ACCEPTED_FULL_HISTORY_CANDIDATE", "BUY_UNLESS_DISPROVED"),
            ("520900", "ACCEPTED_EARLY_OBSERVATION_INPUT", "EARLY_TRIAL_EVALUATION_REQUIRED"),
        ):
            row, history = self.real_row(code)
            evidence = d._active_early_evidence(row)
            self.assertTrue(evidence["historical_contraction"])
            self.assertEqual(evidence["path"],"EARLY_PARTICIPATION_RECOVERY")
            self.assertGreaterEqual(row["amount"],evidence["prior_20d_avg_amount"])
            self.assertGreaterEqual(row["volume"],evidence["prior_20d_avg_volume"])
            audit = d._candidate_gate_audit(row,history,"2026-12-29")
            self.assertEqual(audit["gate_status"],gate)
            self.assertTrue(d._has_independent_candidate_basis(audit))
            item = d._candidate(row,history,"2026-12-29")
            self.assertEqual(item["recommendation_status"],recommendation)
            self.assertFalse(item["trial_confirm_permission"])
            self.assertIsNone(item["trade_signal"])
            for wrong in ({**row,"volume":1},{**row,"amount":d.MIN_AMOUNT},
                          {**row,"broad_quote_source":"UNVERIFIED"},
                          {**row,"_verified_spot_row":{"amount":row["amount"],"volume":row["volume"],"amount_unit":"CNY","volume_unit":"hand"}},
                          {**row,"low":.90*row["_pit_completed_features"]["prior_5d_low"]},
                          {**row,"_discovery_quote_time":{"status":"REFERENCE_ONLY"}}):
                self.assertIsNone(d._active_early_evidence(wrong))
                self.assertIsNone(d._candidate(wrong,history,"2026-12-29"))
        row, history = self.real_row("159851")
        self.assertIsNone(d._candidate(row,history,"2026-12-29")) # broken current recovery not excused

    def test_intraday_staged_not_full_session_confirmation(self):
        row = ActiveEarlyDiscoveryTests().enriched("510100")
        row = {**row, "amount":d.MIN_AMOUNT * 1.5,"volume":1,
               "_discovery_quote_time":{"status":"DIRECTIONAL_ELIGIBLE","effective_market_time_beijing":"2026-12-30T10:00:00+08:00"}}
        e=d._active_early_evidence(row)
        self.assertEqual(e["participation_status"],"INTRADAY_CONFIRMATION_PENDING")
        self.assertFalse(e["amount_recovered"])
        self.assertFalse(e["volume_recovered"])
        item=d._candidate(row,ACTIVE_FIXTURE["samples"]["510100"]["history"],"2026-12-29")
        self.assertEqual(item["recommendation_status"],"EARLY_TRIAL_EVALUATION_REQUIRED")
        self.assertIsNone(item["default_recommendation"])
        for at in ("2026-12-30T15:00:00+08:00","2026-12-30T09:25:00+08:00",None):
            wrong={**row,"_discovery_quote_time":{"status":"DIRECTIONAL_ELIGIBLE","effective_market_time_beijing":at}}
            self.assertIsNone(d._active_early_evidence(wrong))

    def test_exact_high_is_not_missing_and_peer_reports_only_actual_comparable(self):
        a = ActiveEarlyDiscoveryTests().enriched("510100")
        a={**a,"name":"上证50ETF甲"}
        b={**a,"code":"SYNTHETIC", "name":"上证50ETF乙","price":a["price"]*.99}
        missing={**a,"code":"MISSING", "_pit_completed_features":{}}
        cohort=d._build_peer_cohort([a,b,missing])
        self.assertEqual(len(cohort),2)
        ctx=d._peer_context(a,cohort)
        self.assertEqual(ctx["peer_return_5d_percentile"],100)
        self.assertEqual(ctx["peer_sample_count"],2)
        self.assertEqual(ctx["peer_comparison_basis"],"NAME_PROXY_NOT_VERIFIED_SAME_INDEX")
        self.assertIsNone(d._peer_context(missing,cohort)["peer_return_5d_percentile"])
        result=d._active_return_context(ACTIVE_FIXTURE["samples"]["510100"]["history"],{**a,"_peer_context":ctx})
        self.assertEqual(result["distance_to_5d_high_pct"],0)
        self.assertIn("NEAR_5D_HIGH", result["chase_flags"])
        verified={"tracking_index":{"id":"000016.SH","effective_from":"2026-12-29","source":"issuer official index facts"},"source":"issuer"}
        x=d._apply_discovery_product_evidence(a,{a["code"]:verified},"2026-12-30")
        self.assertEqual(d._exposure_key(x),"TRACKING_INDEX:000016.SH")
        self.assertEqual(d._peer_context(x,cohort)["peer_sample_count"],0 + 1)
        future=d._apply_discovery_product_evidence(a,{a["code"]:verified},"2026-12-28")
        self.assertNotIn("_verified_tracking_index",future)

    def test_evidence_tier_before_extension_at_capacity(self):
        items=[{"code":f"B{i}","queue_position":i+1,"candidate_selection_tier":"WATCH_ONLY" if i>=10 else "QUALIFIED","active_early_extension":False} for i in range(12)]
        items.extend([{"code":"E1","queue_position":13,"candidate_selection_tier":"EARLY","active_early_extension":True},
                      {"code":"E2","queue_position":14,"candidate_selection_tier":"EARLY","active_early_extension":True}])
        selected=sorted(items,key=d._candidate_order_key)[:12]
        self.assertEqual({r["code"] for r in selected},{*(f"B{i}" for i in range(10)),"E1","E2"})

    def test_same_lane_independent_evidence_precedes_equivalent_label_only(self):
        row=ActiveEarlyDiscoveryTests().enriched("510100")
        weak={**row,"name":"弱ETF", "code":"WEAK", "_pit_completed_features":{}}
        strong={**row,"name":"强ETF", "code":"STRONG"}
        q=d._interleave_validation_rows([weak,strong],"2026-12-30",1,{"WEAK"})
        self.assertEqual(q[0]["code"],"STRONG")

class CohortResearchFeedbackTests(TestCase):
    def test_observable_cohort_ties_and_no_false_missed_opportunity(self):
        from scripts import discovery_history_maintenance as m
        first={"A:path":{"code":"A","formed_at_beijing":"2026-12-30T10:00:00+08:00"},
               "Z:path":{"code":"Z","formed_at_beijing":"2026-12-30T11:00:00+08:00"}}
        cohort={"A":.08,"B":.08,**{str(i):0 for i in range(18)}}
        receipt=m._cohort_research_receipt(first,cohort,5,"2026-12-30","2027-01-07",{})
        self.assertEqual(receipt["winner_code_count"],2)
        self.assertEqual(receipt["recorded_winner_codes"],["A"])
        self.assertEqual(receipt["unrecorded_winner_codes"],["B"])
        self.assertEqual(receipt["first_recorded_without_cohort_evidence_codes"],["Z"])
        self.assertIn("not a proven eligible missed opportunity",receipt["interpretation"])
        missing=m._cohort_research_receipt(first,{},5,"2026-12-30","2027-01-07",{})
        self.assertEqual(missing["status"],"PENDING_EVIDENCE")
        self.assertNotIn("unrecorded_winner_count",missing)
        current={"research_first_seen":first,"research_coverage":{"T+5":receipt}}
        incoming={"research_first_seen":{"B:path":{"code":"B","formed_at_beijing":"2026-12-30T13:00:00+08:00"}}}
        self.assertEqual(m.merge_research_fields(current,incoming)["research_coverage"],{})
