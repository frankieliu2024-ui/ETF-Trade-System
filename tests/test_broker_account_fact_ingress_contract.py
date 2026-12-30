import json
import tempfile
import copy
import unittest
from pathlib import Path

from scripts.process_state_sync_request import (
    _has_final_broker_positions,
    apply_trade_derived_account_state,
    merge_account_fact,
    normalize_broker_account_fact_ingress,
    validate_broker_account_fact_ingress,
)


class BrokerAccountFactIngressContractTests(unittest.TestCase):
    def request(self):
        return {
            "source": "CHATGPT_USER_BROKER_SCREENSHOT",
            "request_type": "STATE_SYNC_ONLY",
        }

    def test_rejects_position_arrays_before_account_merge(self):
        error = validate_broker_account_fact_ingress(
            self.request(),
            {"positions": [["300750", 200, 346.908, 297.75, 59550.0]]},
        )
        self.assertIn("positions[0] must be an object", error)

    def test_rejects_name_only_or_invalid_code_identity(self):
        error = validate_broker_account_fact_ingress(
            self.request(),
            {"positions": [{"name": "宁德时代", "quantity": 200}]},
        )
        self.assertIn("six-digit security code", error)

    def test_rejects_duplicate_security_codes(self):
        error = validate_broker_account_fact_ingress(
            self.request(),
            {"positions": [
                {"code": "159941", "quantity": 12200},
                {"code": "159941", "quantity": 12200},
            ]},
        )
        self.assertIn("duplicate code 159941", error)

    def test_accepts_minimal_typed_positions_without_guessing_names(self):
        error = validate_broker_account_fact_ingress(
            self.request(),
            {"positions": [
                {"code": "300750", "quantity": 200, "asset_type": "STOCK"},
                {"code": "159941", "quantity": 12200, "asset_type": "ETF"},
            ]},
        )
        self.assertEqual(error, "")

    def test_moves_explicit_non_security_asset_without_inventing_identity(self):
        request = self.request()
        supplied = {
            "positions": [
                {"name": "纳指ETF", "code": "159941", "quantity": 12200, "asset_type": "ETF"},
                {"name": "华纬发债", "code": None, "quantity": 10, "asset_type": "BOND"},
            ]
        }
        normalized, moved = normalize_broker_account_fact_ingress(request, supplied)
        self.assertEqual(moved, 1)
        self.assertEqual([p["code"] for p in normalized["positions"]], ["159941"])
        self.assertEqual(normalized["unresolved_assets"][0]["name"], "华纬发债")
        self.assertEqual(normalized["unresolved_assets"][0]["identity_status"], "UNRESOLVED_NON_SECURITY_ASSET")
        self.assertEqual(validate_broker_account_fact_ingress(request, normalized), "")

    def test_confirmed_convertible_bond_code_normalizes_to_other_security(self):
        request = self.request()
        supplied = {"positions": [
            {"name": "华纬转债", "code": "127118", "quantity": 10,
             "asset_type": "CONVERTIBLE_BOND", "market_value": 1000},
        ]}
        normalized, moved = normalize_broker_account_fact_ingress(request, supplied)
        self.assertEqual(moved, 0)
        self.assertEqual(normalized["positions"][0]["asset_type"], "OTHER")
        self.assertEqual(normalized["positions"][0]["security_type"], "CONVERTIBLE_BOND")
        self.assertEqual(normalized["positions"][0]["code"], "127118")
        self.assertEqual(normalized["positions"][0]["market_value"], 1000)
        self.assertEqual(validate_broker_account_fact_ingress(request, normalized), "")

    def test_unknown_six_digit_asset_type_still_rejected(self):
        request = self.request()
        normalized, _ = normalize_broker_account_fact_ingress(
            request, {"positions": [{"code": "127118", "quantity": 10,
                                     "asset_type": "UNVERIFIED_TYPE"}]})
        self.assertIn("asset_type is invalid",
                      validate_broker_account_fact_ingress(request, normalized))

    def test_non_broker_requests_are_not_reclassified_by_this_contract(self):
        self.assertEqual(
            validate_broker_account_fact_ingress(
                {"source": "OTHER"},
                {"positions": [["legacy", "shape"]]},
            ),
            "",
        )


ROOT = Path(__file__).resolve().parents[1]


class AccountClosePublicationTests(unittest.TestCase):
    def test_complete_trade_refresh_rebinds_summary_without_replaying_the_fill(self):
        request = {"source": "CHATGPT_USER_BROKER_SCREENSHOT",
                   "request_id": "new-broker-facts", "request_type": "TRADE_FACT_REFRESH",
                   "submitted_at_beijing": "2026-12-29T17:05:00+08:00"}
        supplied = {"positions_completeness": "COMPLETE",
                    "positions": [{"code": "563900", "quantity": 4300, "market_value": 5000}],
                    "total_asset": 10000, "stock_market_value": 5000, "cash": 5000}
        prior = dict(total_asset=9000, stock_market_value=4300, cash=4700,
                     positions=[{"code": "563900", "quantity": 8600}],
                     account_snapshot_id="prior", account_snapshot_source_request_id="prior",
                     reported_total_asset=9000, reported_stock_market_value=4300,
                     broker_reported_available_cash=4700, holding_pnl=None)
        normalized, _ = normalize_broker_account_fact_ingress(request, supplied)
        self.assertTrue(_has_final_broker_positions(supplied))
        candidate = merge_account_fact(prior, normalized)
        self.assertEqual(candidate["positions"][0]["quantity"], 4300)
        self.assertEqual(candidate["account_snapshot_source_request_id"], "new-broker-facts")
        self.assertNotEqual(candidate["account_snapshot_id"], "prior")
        self.assertEqual(candidate["reported_total_asset"], 10000)
        self.assertEqual(candidate["reported_stock_market_value"], 5000)
        self.assertEqual(candidate["broker_reported_available_cash"], 5000)
        self.assertIsNone(candidate["holding_pnl"])
        rerun, _ = normalize_broker_account_fact_ingress(request, copy.deepcopy(supplied))
        self.assertEqual(rerun["account_snapshot_id"], candidate["account_snapshot_id"])
        self.assertEqual(merge_account_fact(candidate, rerun), candidate)

    def test_materialized_delta_is_not_a_final_holdings_snapshot(self):
        prior = {"cash": 10000, "positions": [{"code": "563900", "quantity": 0}]}
        materialized = dict(prior, positions_completeness="CARRY_FORWARD_PLUS_CONFIRMED_TRADE_DELTA")
        self.assertFalse(_has_final_broker_positions(materialized))
        self.assertFalse(_has_final_broker_positions(dict(prior, positions_completeness="PARTIAL")))
        self.assertTrue(_has_final_broker_positions({"positions": [], "positions_completeness": "COMPLETE"}))
        trade = {"event_id": "only-fill", "side": "BUY", "code": "563900", "quantity": 4300, "price": 1, "fee_amount": 0}
        updated = apply_trade_derived_account_state(prior, materialized, [trade])
        self.assertEqual(updated["positions"][0]["quantity"], 4300)
        self.assertEqual(updated["cash"], 5700)
        updated["confirmed_trades"] = [trade]
        replay = apply_trade_derived_account_state(updated, updated, [trade])
        self.assertEqual(replay["positions"][0]["quantity"], 4300)
        self.assertEqual(replay["cash"], 5700)

    def test_review_node_publication_rebuilds_context_after_rebase(self):
        workflow = (ROOT / ".github/workflows/market-snapshot.yml").read_text()
        publish = workflow.split("- name: Publish complete A-share snapshot batch", 1)[1]
        marker = "python scripts/build_post_market_review.py --context-only"
        self.assertLess(publish.index("git reset --hard origin/main"), publish.index(marker))
        self.assertLess(publish.index("current[\"account_snapshot_id\"]"), publish.index(marker))
        self.assertIn('current.get("latest_valid_node") in {"1130", "close", "1500"}', publish)
        self.assertLess(publish.index(marker), publish.index("review context same-batch publication verified"))
        self.assertIn('"latest_snapshot", "snapshot_commit"', publish)
        self.assertIn('"account_snapshot_id", "account_fact_updated_at"', publish)
        self.assertLess(publish.index(marker), publish.index("git add -- data/state/review_context.json"))
        self.assertLess(publish.index("git add -- data/state/review_context.json"), publish.index("git push origin HEAD:main"))

    def test_peak_lifecycle_is_rebuilt_from_latest_main_not_stashed_or_cached_state(self):
        account = (ROOT / ".github/workflows/account-fact-maintenance.yml").read_text()
        canonical = account.split("- name: Publish canonical account fact immediately", 1)[1].split("- name: Rebuild execution quality projection", 1)[0]
        restore = "git restore --source=HEAD --staged --worktree -- data/state/fixed_ratio_position_metrics.json"
        self.assertLess(canonical.index("git stash pop"), canonical.index(restore))
        self.assertIn("sync_dashboard_projection(Path.cwd())", canonical)
        derived = account.split("- name: Commit derived account projections", 1)[1]
        self.assertIn("fixed-ratio lifecycle state is not valid", derived)
        self.assertLess(derived.index("git reset --hard origin/main"), derived.index(restore))
        self.assertIn("|data/state/fixed_ratio_position_metrics.json)", derived)

        market = (ROOT / ".github/workflows/market-snapshot.yml").read_text()
        publish = market.split("- name: Publish complete A-share snapshot batch", 1)[1]
        skip = 'if [ "$file" = "data/state/fixed_ratio_position_metrics.json" ]; then continue; fi'
        self.assertLess(publish.index("git reset --hard origin/main"), publish.index(skip))
        self.assertLess(publish.index(skip), publish.index('cp "/tmp/etf-a-share-batch-publish/$file" "$file"'))
        self.assertLess(publish.index("sync_dashboard_projection(Path.cwd())"), publish.index("update_holding_risk_projection(root, context)"))
        self.assertLess(publish.index("update_holding_risk_projection(root, context)"), publish.index('git add -- "${publish_paths[@]}" data/state/snapshot_publish_manifest.json'))

    def test_deferred_check_explicitly_says_no_full_report(self):
        workflow = (ROOT / ".github/workflows/system-consistency.yml").read_text()
        gate = workflow.split("- name: Gate consistency on canonical derived recovery", 1)[1].split("- name: Run full system consistency check", 1)[0]
        self.assertIn("全量一致性：延期（未运行）", gate)
        self.assertIn('>> "$GITHUB_STEP_SUMMARY"', gate)



class AccountScreenshotClosureTests(unittest.TestCase):
    def setUp(self):
        self.request = {"source": "CHATGPT_USER_BROKER_SCREENSHOT",
                        "request_id": "test", "request_type": "ACCOUNT_FACT_REFRESH",
                        "submitted_at_beijing": "2026-12-31T16:00:00+08:00"}
        self.prior = {"updated_at": "2026-12-31T15:00:00+08:00",
                      "account_snapshot_observed_at": "2026-12-31T15:00:00+08:00",
                      "total_asset": 1000, "cash": 700, "stock_market_value": 300,
                      "positions": [{"code": "159001", "quantity": 100, "market_value": 100, "cost": 1},
                                    {"code": "159002", "quantity": 100, "market_value": 200, "cost": 2}]}

    def normalize(self, fact, **request):
        return normalize_broker_account_fact_ingress({**self.request, **request}, fact)[0]

    def test_partial_and_unmarked_positions_do_not_erase_other_facts(self):
        for mode in ("PARTIAL", None):
            fact = {"positions": [{"code": "159001", "quantity": 100}]}
            if mode:
                fact["positions_completeness"] = mode
            out = merge_account_fact(self.prior, self.normalize(fact))
            self.assertEqual([p["code"] for p in out["positions"]], ["159001", "159002"])
            self.assertEqual(out["positions"][0]["cost"], 1)
            self.assertEqual(out["cash"], 700)
            self.assertEqual(out["account_positions_status"], "PARTIAL_OBSERVATION")

    def test_explicit_empty_complete_holdings_is_not_missing(self):
        out = merge_account_fact(self.prior, self.normalize({"positions": [], "positions_completeness": "COMPLETE"}))
        self.assertEqual(out["positions"], [])
        self.assertEqual(out["account_positions_status"], "COMPLETE_POSITIONS_ONLY")
        self.assertEqual(out["cash"], 700)

    def test_full_trade_snapshot_is_validated_like_account_snapshot(self):
        fact = {"positions_completeness": "COMPLETE", "positions": [{"code": "159001", "quantity": 100, "market_value": 100}],
                "total_asset": 99999, "cash": 700, "stock_market_value": 100}
        with self.assertRaisesRegex(ValueError, "reconciliation failed"):
            merge_account_fact(self.prior, self.normalize(fact, request_type="TRADE_FACT_REFRESH"))
        fact["total_asset"] = 800
        out = merge_account_fact(self.prior, self.normalize(fact, request_type="TRADE_FACT_REFRESH"))
        self.assertEqual(out["positions"][0]["quantity"], 100)
        self.assertEqual(out["cash"], 700)

    def test_observation_time_not_upload_time_controls_staleness(self):
        from scripts.process_state_sync_request import account_fact_is_older
        incoming = self.normalize({"positions": [], "positions_completeness": "COMPLETE",
                                   "source_snapshot_time_beijing": "2026-12-30T15:00:00+08:00"},
                                  market_fact_boundary_beijing="2026-12-31T16:00:00+08:00")
        self.assertTrue(account_fact_is_older(self.prior, incoming))
        self.assertEqual(incoming["broker_displayed_at_beijing"], "2026-12-30T15:00:00+08:00")

    def test_trade_delta_cannot_sell_more_than_known_holdings(self):
        trade = {"event_id": "sell", "code": "159001", "side": "SELL", "quantity": 200, "price": 1}
        with self.assertRaisesRegex(ValueError, "oversell"):
            apply_trade_derived_account_state(self.prior, self.prior, [trade])
        self.assertEqual(self.prior["cash"], 700)

    def test_trade_delta_marks_summary_as_last_observed_and_replay_is_idempotent(self):
        trade = {"event_id": "buy", "code": "159001", "side": "BUY", "quantity": 10, "price": 1, "fee_amount": 0}
        out = apply_trade_derived_account_state(self.prior, self.prior, [trade])
        self.assertEqual(out["positions"][0]["quantity"], 110)
        self.assertEqual(out["cash"], 690)
        self.assertEqual(out["account_summary_status"], "LAST_BROKER_SNAPSHOT_AFTER_TRADE")
        again = apply_trade_derived_account_state(out, out, [trade])
        self.assertEqual(again["cash"], 690)
        self.assertEqual(again["positions"][0]["quantity"], 110)

    def test_distinct_broker_execution_ids_survive_same_second(self):
        from scripts.process_state_sync_request import _request_trade_events, _trade_idempotency_key
        base = {"code": "159001", "side": "BUY", "quantity": 100, "price": 1,
                "executed_at_beijing": "2026-12-31T10:00:01+08:00"}
        a, b = {**base, "broker_execution_id": "A"}, {**base, "broker_execution_id": "B"}
        rows = _request_trade_events({"account_fact": {"confirmed_trades": [a, b, a]}})
        self.assertEqual([x["broker_execution_id"] for x in rows], ["A", "B"])
        self.assertNotEqual(_trade_idempotency_key(a, ""), _trade_idempotency_key(b, ""))

    def test_readback_distinguishes_same_economics_by_broker_id(self):
        from scripts.process_state_sync_request import resolve_published_broker_fill
        base = {"code": "159001", "side": "BUY", "quantity": 100, "price": 1,
                "executed_at_beijing": "2026-12-31T10:00:01+08:00", "execution_status": "EXECUTED"}
        events = [{**base, "event_id": "one", "broker_execution_id": "A"},
                  {**base, "event_id": "two", "broker_execution_id": "B"}]
        self.assertEqual(resolve_published_broker_fill({**base, "broker_execution_id": "B"}, events), "two")
        with self.assertRaises(ValueError):
            resolve_published_broker_fill(base, events)

    def test_confirmed_history_is_not_replaced_by_latest_screenshot(self):
        old = {"event_id": "old", "code": "159001", "side": "BUY", "quantity": 100, "price": 1}
        self.prior["confirmed_trades"] = [old]
        fact = {"confirmed_trades": [{"event_id": "new", "code": "159002", "side": "BUY", "quantity": 10, "price": 2}]}
        out = merge_account_fact(self.prior, self.normalize(fact, request_type="TRADE_FACT_REFRESH"))
        self.assertEqual([x["event_id"] for x in out["confirmed_trades"]], ["old", "new"])

    def test_stale_overlay_and_failed_quote_cannot_override_dashboard(self):
        from scripts.sync_formal_files import load_intraday_trade_overlay, overlay_latest_market_prices
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            state = root / "data/state"
            state.mkdir(parents=True)
            (state / "intraday_trade_overlay.json").write_text(json.dumps({
                "status": "ACTIVE", "base_account_updated_at": "older", "positions": [{"code": "159001", "quantity": 999}]}))
            self.assertEqual(load_intraday_trade_overlay(root, self.prior), self.prior)
            (state / "CURRENT.json").write_text(json.dumps({"latest_snapshot": "snapshot.json"}))
            (root / "snapshot.json").write_text(json.dumps({"quality_status": "DEGRADED", "rows": [
                {"symbol": "159001", "quality_status": "FAILED", "close": 999}]}))
            row = overlay_latest_market_prices(root, [{"code": "159001", "last_price": 1}])[0]
            self.assertEqual(row["last_price"], 1)
            self.assertFalse(row["fixed_ratio_quote"]["eligible"])


if __name__ == "__main__":
    unittest.main()
