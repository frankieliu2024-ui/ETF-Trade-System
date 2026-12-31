import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from scripts import discovery_history_maintenance as archive
from scripts.formal_etf_opportunity_discovery import _retain_midday_research_references as retain


class MiddayResearchReferenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.day = "2026-12-31"
        self.path = "data/market/snapshots/2026-12-31_111935.json"
        self.snapshot = {"market_date": self.day, "node": "live",
                         "captured_at_beijing": self.day+"T11:19:35+08:00"}
        dest = self.root / self.path
        dest.parent.mkdir(parents=True)
        dest.write_text(json.dumps(self.snapshot))
        self.identity = archive.digest(self.snapshot)
        self.proof = {"status": "DIRECTIONAL_ELIGIBLE", "reason": "SAME_DAY_SESSION_QUOTE",
                      "provider_observed_quote_time_beijing": self.day+"T11:19:39+08:00",
                      "effective_market_time_beijing": self.day+"T11:19:39+08:00"}
        self.old = {"code": "159001", "price": 1.02, "quote_time_evidence": self.proof}
        self.previous = {"market_date": self.day, "latest_snapshot": self.path,
            "source_snapshot_identity": self.identity, "generated_at_beijing": self.day+"T11:20:25+08:00",
            "discovery": {"research_trace": {"objects": [self.old]}}}
        self.saved = {"source_snapshot_identity": self.identity, "signal_price": 1.02,
            "quote_time_evidence": self.proof, "features": {"current_observation_eligible": True,
                "current_price": 1.02, "current_effective_time": self.proof["effective_market_time_beijing"],
                "current_return_1d_pct": 2.0}}
        self.trace = {"nodes": {self.identity: {}}, "objects": {"159001": {"latest": self.saved}}}
        archive.write_archive(self.root, self.day, {"market_date": self.day, "histories": {}, "research_trace": self.trace})
        self.midday = {"market_date": self.day, "node": "1130", "market_phase": "MIDDAY_BREAK",
                       "captured_at_beijing": self.day+"T11:31:09+08:00"}
        self.now = datetime.fromisoformat(self.day+"T11:32:32+08:00")
        self.row = {"code": "159001", "price": 1.05, "prev_close": 1.0, "volume": 500,
                    "amount": 700, "high": 1.06, "low": 1.01, "open": 1.03,
                    "_discovery_quote_time": {"status": "REFERENCE_ONLY",
                        "reason": "MIDDAY_EFFECTIVE_MARKET_TIME_UNVERIFIED"}}

    def run_retain(self, **kw):
        return retain(self.root, [kw.get("row", self.row)], kw.get("previous", self.previous),
                      kw.get("snapshot", self.midday), self.day, self.now)

    def test_original_price_and_time_only(self):
        rows, n = self.run_retain()
        self.assertEqual(n, 1)
        r = rows[0]
        self.assertEqual(r["price"], 1.02)
        self.assertEqual(r["change_pct"], 2.0)
        self.assertEqual(r["_discovery_quote_time"]["reference_snapshot_identity"], self.identity)
        self.assertEqual(r["_discovery_quote_time"]["effective_market_time_beijing"], self.proof["effective_market_time_beijing"])
        self.assertTrue(r["_discovery_quote_time"]["research_only"])
        for k in ("volume", "amount", "high", "low", "open"):
            self.assertNotIn(k, r)
        self.assertEqual(self.row["price"], 1.05)

    def test_reject_unbound_or_conflicting_facts(self):
        for prev in ({**self.previous, "source_snapshot_identity": "bad"},
                     {**self.previous, "market_date": "2026-12-30"},
                     {**self.previous, "generated_at_beijing": self.day+"T11:32:00+08:00"}):
            self.assertEqual(self.run_retain(previous=prev)[1], 0)
        self.assertEqual(self.run_retain(row={**self.row, "prev_close": 0.9})[1], 0)
        self.saved["signal_price"] = 1.03
        archive.write_archive(self.root, self.day, {"market_date": self.day, "histories": {}, "research_trace": self.trace})
        self.assertEqual(self.run_retain()[1], 0)

    def test_stale_future_and_wrong_phase_do_not_retain(self):
        for cutoff in ("2026-12-31T11:35:00+08:00", "2026-12-31T11:19:00+08:00"):
            self.assertEqual(self.run_retain(snapshot={**self.midday, "captured_at_beijing": cutoff})[1], 0)
        self.assertEqual(self.run_retain(snapshot={**self.midday, "node": "live", "market_phase": "CONTINUOUS_MORNING"})[1], 0)

    def test_fresh_or_non_time_rejection_is_untouched(self):
        for proof in ({"status": "DIRECTIONAL_ELIGIBLE", "reason": "VERIFIED_MORNING_REFERENCE"},
                      {"status": "REFERENCE_ONLY", "reason": "NON_TRADABLE_QUOTE"}):
            row = {**self.row, "_discovery_quote_time": proof}
            rows, n = self.run_retain(row=row)
            self.assertEqual(n, 0)
            self.assertEqual(rows[0], row)

    def test_same_snapshot_retry_keeps_original_provenance(self):
        first, _ = self.run_retain()
        p = first[0]["_discovery_quote_time"]
        current_id = archive.digest(self.midday)
        current_path = "data/market/snapshots/2026-12-31_113109.json"
        (self.root / current_path).write_text(json.dumps(self.midday))
        old = {"code": "159001", "price": 1.02, "quote_time_evidence": p}
        previous = {"market_date": self.day, "latest_snapshot": current_path,
            "source_snapshot_identity": current_id, "generated_at_beijing": self.day+"T11:32:32+08:00",
            "discovery": {"research_trace": {"objects": [old]}}}
        self.saved.update(source_snapshot_identity=current_id, quote_time_evidence=p)
        self.trace["nodes"][current_id] = {}
        archive.write_archive(self.root, self.day, {"market_date": self.day, "histories": {}, "research_trace": self.trace})
        rows, n = self.run_retain(previous=previous)
        self.assertEqual(n, 1)
        self.assertEqual(rows[0]["_discovery_quote_time"]["reference_snapshot_identity"], self.identity)
