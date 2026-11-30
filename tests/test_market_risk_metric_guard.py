import json
import tempfile
import unittest
from pathlib import Path

from scripts.state_manager import build_etf_strategy_risk_metrics
from scripts.build_e2e_status import risk_component
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def latest_formal_review_risk(root: Path) -> tuple[float, str]:
    equity = read_json(root / "data" / "state" / "etf_strategy_equity.json")
    summary = equity.get("summary") or {}
    if summary.get("current_strategy_return_pct_gross") is not None:
        return float(summary["current_strategy_return_pct_gross"]), "data/state/etf_strategy_equity.json"
    candidates = []
    review_dir = root / "events" / "reviews"
    for path in review_dir.glob("*.json") if review_dir.exists() else []:
        event = read_json(path)
        review = event.get("review") or event.get("formal_review") or {}
        fact = review.get("etf_strategy_known_net") or {}
        try:
            risk = float(fact.get("etf_strategy_risk_rate_pct"))
        except (TypeError, ValueError):
            continue
        updated = str(event.get("updated_at_beijing") or event.get("account_updated_at") or "")
        if not updated:
            continue
        candidates.append((updated, risk, str(path.relative_to(root)).replace("\\", "/")))
    if not candidates:
        raise AssertionError("no formal ETF strategy risk review available")
    _, risk, source = max(candidates, key=lambda item: item[0])
    return risk, source


class TestMarketRiskMetricGuard(unittest.TestCase):
    def test_formal_review_overrides_stale_reconstruction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data" / "state").mkdir(parents=True)
            (root / "events" / "reviews").mkdir(parents=True)
            (root / "data" / "state" / "account_fact.json").write_text(
                json.dumps({
                    "status": "VALID",
                    "updated_at": "2026-08-28T10:31:00+08:00",
                    "source": "TEST",
                    "positions": [],
                }),
                encoding="utf-8",
            )
            (root / "data" / "state" / "etf_strategy_equity.json").write_text(
                json.dumps({
                    "generated_at": "2026-08-28T12:00:00+08:00",
                    "summary": {
                        "starting_etf_strategy_capital": 200000,
                        "known_net_current_strategy_return_pct": -8.30,
                        "known_net_current_strategy_equity": 183400,
                    },
                }),
                encoding="utf-8",
            )
            (root / "ETF当前状态_DASHBOARD.md").write_text(
                "> 更新时间：2026-08-28 11:30\n|ETF策略风险率|约-6.18%|\n",
                encoding="utf-8",
            )
            (root / "events" / "reviews" / "2026-08-28.json").write_text(
                json.dumps({
                    "updated_at_beijing": "2026-08-28T11:30:00+08:00",
                    "market_date": "2026-08-28",
                    "review": {
                        "etf_strategy_known_net": {
                            "etf_strategy_risk_rate_pct": -6.18,
                            "known_net_strategy_equity": 187640,
                        }
                    },
                }),
                encoding="utf-8",
            )

            result = build_etf_strategy_risk_metrics(root)
            self.assertEqual(result["etf_strategy_risk_pct"], -6.18)
            self.assertEqual(result["reconstruction_risk_pct"], -8.30)
            self.assertIn("events/reviews/2026-08-28.json", result["risk_source"])
            self.assertIn("FORMAL_REVIEW_PRIMARY", result["equity_data_quality"])

    def test_dashboard_cannot_fallback_when_no_formal_review_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data" / "state").mkdir(parents=True)
            (root / "data" / "state" / "CURRENT.json").write_text(
                json.dumps({"market_date": "2026-08-28"}), encoding="utf-8"
            )
            (root / "data" / "state" / "account_fact.json").write_text(
                json.dumps({"status": "VALID", "positions": []}), encoding="utf-8"
            )
            (root / "data" / "state" / "etf_strategy_equity.json").write_text(
                json.dumps({
                    "generated_at": "2026-08-28T12:00:00+08:00",
                    "as_of_transaction_date": "2026-08-27",
                    "summary": {
                        "starting_etf_strategy_capital": 200000,
                        "known_net_current_strategy_return_pct": -8.30,
                    },
                }), encoding="utf-8"
            )
            (root / "ETF当前状态_DASHBOARD.md").write_text(
                "> 更新时间：2026-08-28 11:30\\n|ETF策略风险率|约-6.18%|\\n",
                encoding="utf-8",
            )

            result = build_etf_strategy_risk_metrics(root)
            self.assertIsNone(result["etf_strategy_risk_pct"])
            self.assertNotEqual(result["risk_source"], "ETF当前状态_DASHBOARD.md")
            self.assertEqual(result["reconstruction_fresh_for_market_date"], False)

    def test_fresh_reconstruction_is_allowed_without_formal_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data" / "state").mkdir(parents=True)
            (root / "data" / "state" / "CURRENT.json").write_text(
                json.dumps({"market_date": "2026-08-28"}), encoding="utf-8"
            )
            (root / "data" / "state" / "account_fact.json").write_text(
                json.dumps({"status": "VALID", "positions": []}), encoding="utf-8"
            )
            (root / "data" / "state" / "etf_strategy_equity.json").write_text(
                json.dumps({
                    "generated_at": "2026-08-28T12:00:00+08:00",
                    "as_of_transaction_date": "2026-08-28",
                    "summary": {"known_net_current_strategy_return_pct": -8.30},
                }), encoding="utf-8"
            )
            (root / "ETF当前状态_DASHBOARD.md").write_text(
                "|ETF策略风险率|约-6.18%|\\n", encoding="utf-8"
            )

            result = build_etf_strategy_risk_metrics(root)
            self.assertEqual(result["etf_strategy_risk_pct"], -8.30)
            self.assertEqual(result["risk_source"], "data/state/etf_strategy_equity.json")

    def test_e2e_risk_ignores_dashboard_when_reconstruction_stale(self):
        equity = {
            "generated_at": "2026-08-28T12:00:00+08:00",
            "as_of_transaction_date": "2026-08-27",
            "summary": {"known_net_current_strategy_return_pct": -8.30},
        }
        with patch("scripts.build_e2e_status.latest_formal_review_risk", return_value={}):
            result = risk_component(equity, {"market_date": "2026-08-28"})
        self.assertEqual(result["status"], "DEGRADED")
        self.assertIsNone(result["etf_strategy_risk_pct"])
        self.assertNotEqual(result["source"], "ETF当前状态_DASHBOARD.md")

    def test_e2e_risk_keeps_historical_formal_known_net_as_degraded(self):
        equity = {
            "generated_at": "2026-09-29T01:15:02+00:00",
            "as_of_transaction_date": "2026-09-29",
            "summary": {"known_net_current_strategy_return_pct": -7.29},
        }
        formal = {
            "risk_pct": -7.29,
            "source": "events/reviews/2026-09-29.json",
            "updated_at": "2026-09-29T09:15:02+08:00",
            "market_date": "2026-09-29",
        }
        with patch("scripts.build_e2e_status.latest_formal_review_risk", return_value=formal):
            result = risk_component(equity, {"market_date": "2026-10-16"})
        self.assertEqual(result["status"], "DEGRADED")
        self.assertIsNone(result["etf_strategy_risk_pct"])
        self.assertEqual(result["data_quality"], "HISTORICAL_KNOWN_NET_COMPATIBILITY_ONLY")
        self.assertEqual(result["historical_risk_source"], "events/reviews/2026-09-29.json")

    def test_close_review_with_degraded_evidence_is_not_ready(self):
        import scripts.build_e2e_status as e2e_status

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "data" / "state"
            reviews = root / "events" / "reviews"
            state.mkdir(parents=True)
            reviews.mkdir(parents=True)
            market_date = "2026-10-16"
            closure = {
                "market_date": market_date,
                "status": "CLOSED",
                "formal_review_path": f"events/reviews/{market_date}.json",
                "review_evidence_status": "DEGRADED",
                "business_completion_status": "DEGRADED",
            }
            current = {"market_date": market_date, "close_review_closure": closure}
            (state / f"close_review_closure_{market_date}.json").write_text(json.dumps(closure), encoding="utf-8")
            (reviews / f"{market_date}.json").write_text(
                json.dumps({"event_type": "FORMAL_POST_CLOSE_REVIEW", "market_date": market_date, "review": {}}),
                encoding="utf-8",
            )
            trigger = {"market_date": market_date, "market_close": True, "status": "READY_FOR_REVIEW"}
            trigger_path = root / "post_market_review_event.json"
            trigger_path.write_text(json.dumps(trigger), encoding="utf-8")
            with patch.object(e2e_status, "STATE", state), patch.object(e2e_status, "REVIEW_DIR", reviews), patch.object(e2e_status, "POST_MARKET_REVIEW", trigger_path):
                result = e2e_status.close_review_component(current)
        self.assertEqual(result["status"], "DEGRADED")
        self.assertEqual(result["review_evidence_status"], "DEGRADED")
        self.assertEqual(result["business_completion_status"], "DEGRADED")

    def test_e2e_risk_blocks_when_all_machine_sources_missing(self):
        with patch("scripts.build_e2e_status.latest_formal_review_risk", return_value={}):
            result = risk_component({"summary": {}}, {"market_date": "2026-08-28"})
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIsNone(result["etf_strategy_risk_pct"])

    def test_new_market_day_without_new_account_fact_keeps_gross_risk_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "data" / "state"
            state.mkdir(parents=True)
            (state / "CURRENT.json").write_text(
                json.dumps({"market_date": "2026-10-19"}), encoding="utf-8"
            )
            (state / "account_fact.json").write_text(
                json.dumps({
                    "status": "VALID",
                    "last_confirmed_market_date": "2026-10-16",
                    "updated_at": "2026-10-16T15:00:00+08:00",
                    "positions": [],
                }), encoding="utf-8"
            )
            (state / "etf_strategy_equity.json").write_text(
                json.dumps({
                    "as_of_transaction_date": "2026-10-16",
                    "summary": {
                        "starting_etf_strategy_capital": 200000,
                        "current_strategy_return_pct_gross": -12.7534,
                        "current_gross_strategy_equity": 174493.30,
                    },
                }), encoding="utf-8"
            )
            (state / "skfolio_risk_evidence.json").write_text(
                json.dumps({
                    "status": "READY",
                    "data_alignment": "ALIGNED_WITH_CURRENT_MARKET_DATE",
                    "current_market_date": "2026-10-16",
                    "risk_data_end": "2026-10-16",
                }), encoding="utf-8"
            )
            result = build_etf_strategy_risk_metrics(root)
            self.assertEqual(result["etf_strategy_risk_pct"], -12.75)
            self.assertTrue(result["reconstruction_fresh_for_market_date"])

    def test_live_decision_and_query_context_match_latest_formal_risk(self):
        formal_risk, formal_source = latest_formal_review_risk(REPO_ROOT)
        from scripts.state_manager import build_decision_context
        from scripts.build_query_context import build as build_query
        decision = build_decision_context(REPO_ROOT)
        query = build_query(REPO_ROOT)

        decision_metric = decision.get("etf_strategy_risk_metrics") or {}
        query_decision = query.get("decision_context") or {}
        query_metric = query_decision.get("etf_strategy_risk_metrics") or {}

        self.assertIsNotNone(decision_metric.get("etf_strategy_risk_pct"))
        self.assertIsNotNone(query_metric.get("etf_strategy_risk_pct"))
        self.assertAlmostEqual(float(decision_metric["etf_strategy_risk_pct"]), formal_risk, delta=0.01)
        self.assertAlmostEqual(float(query_metric["etf_strategy_risk_pct"]), formal_risk, delta=0.01)
        self.assertEqual(decision_metric.get("risk_source"), formal_source)
        self.assertEqual(query_metric.get("risk_source"), formal_source)
        self.assertEqual(
            decision_metric.get("risk_source"),
            "data/state/etf_strategy_equity.json",
            "current Gross reconstruction is the formal risk source; historical Known-net cannot override it",
        )

    def test_current_gross_owner_is_available_to_decision_and_e2e_even_with_pending_fee(self):
        from scripts.state_manager import build_decision_context

        decision = build_decision_context(REPO_ROOT)
        metric = decision["etf_strategy_risk_metrics"]
        equity = read_json(REPO_ROOT / "data" / "state" / "etf_strategy_equity.json")
        gross = float(equity["summary"]["current_strategy_return_pct_gross"])
        self.assertAlmostEqual(float(metric["etf_strategy_risk_pct"]), gross, delta=0.01)
        self.assertEqual(metric["risk_source"], "data/state/etf_strategy_equity.json")
        self.assertTrue(equity["summary"].get("pending_fees_do_not_block_gross"))


    def test_live_risk_context_contract(self):
        """Build the live risk/query context once for the consistency gate."""
        formal_risk, formal_source = latest_formal_review_risk(REPO_ROOT)
        from scripts.state_manager import build_decision_context
        from scripts.build_query_context import build as build_query

        # This contract validates risk-fact precedence, not live quote transport.
        # Keep the non-production consistency lane hermetic; production callers
        # retain the normal market quote router and refresh semantics.
        empty_quote_context = {"quotes": [], "failures": [], "decision_freshness": {}}
        with patch("scripts.state_manager.build_market_quote_context", return_value=empty_quote_context), \
             patch("scripts.build_query_context.build_market_quote_context", return_value=empty_quote_context), \
             patch("scripts.state_manager.build_lifecycle_projection", return_value={}):
            decision = build_decision_context(REPO_ROOT)
            query = build_query(REPO_ROOT)
        decision_metric = decision.get("etf_strategy_risk_metrics") or {}
        query_metric = (query.get("decision_context") or {}).get("etf_strategy_risk_metrics") or {}
        equity = read_json(REPO_ROOT / "data" / "state" / "etf_strategy_equity.json")
        gross = float(equity["summary"]["current_strategy_return_pct_gross"])

        self.assertIsNotNone(decision_metric.get("etf_strategy_risk_pct"))
        self.assertIsNotNone(query_metric.get("etf_strategy_risk_pct"))
        self.assertAlmostEqual(float(decision_metric["etf_strategy_risk_pct"]), formal_risk, delta=0.01)
        self.assertAlmostEqual(float(query_metric["etf_strategy_risk_pct"]), formal_risk, delta=0.01)
        self.assertAlmostEqual(float(decision_metric["etf_strategy_risk_pct"]), gross, delta=0.01)
        self.assertEqual(decision_metric.get("risk_source"), formal_source)
        self.assertEqual(query_metric.get("risk_source"), formal_source)
        self.assertEqual(decision_metric.get("risk_source"), "data/state/etf_strategy_equity.json")
        self.assertTrue(equity["summary"].get("pending_fees_do_not_block_gross"))


if __name__ == "__main__":
    unittest.main()