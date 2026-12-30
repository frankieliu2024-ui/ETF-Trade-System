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
                    "positions": [{"code": "563900", "quantity": 4300}],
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


if __name__ == "__main__":
    unittest.main()
