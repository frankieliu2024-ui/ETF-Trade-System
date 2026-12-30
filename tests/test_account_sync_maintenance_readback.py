import json
import tempfile
import subprocess
import sys
import unittest
from pathlib import Path

from scripts.process_state_sync_request import normalize_broker_account_fact_ingress, resolve_published_broker_fill


class PublishedBrokerFillTests(unittest.TestCase):
    def setUp(self):
        self.trade = {
            "event_id": "screenshot-alias", "code": "159999", "side": "BUY",
            "quantity": 100, "price": "1.230", "executed_at_beijing": "2026-12-22T13:06:35+08:00",
        }
        self.original = {
            **self.trade, "event_id": "canonical-fill", "execution_status": "EXECUTED",
            "price": 1.23, "executed_at_beijing": "2026-12-22T05:06:35Z",
            "confirmed_at_beijing": "2026-12-24T17:09:00+08:00",
            "linked_decision_id": "FORMAL_COMPLETION:original",
        }

    def test_alias_resolves_to_original_on_each_readback(self):
        alias = {**self.trade, "execution_status": "SUPERSEDED"}
        for _ in range(2):
            self.assertEqual(resolve_published_broker_fill(self.trade, [alias, self.original]), "canonical-fill")

    def test_confirmation_time_is_not_execution_evidence(self):
        prior = {**self.original, "executed_at_beijing": self.original["confirmed_at_beijing"]}
        with self.assertRaises(ValueError):
            resolve_published_broker_fill(self.trade, [prior])

    def test_different_amount_or_ambiguous_alias_fails_closed(self):
        with self.assertRaises(ValueError):
            resolve_published_broker_fill(self.trade, [{**self.original, "quantity": 200}])
        with self.assertRaises(ValueError):
            resolve_published_broker_fill(self.trade, [self.original, {**self.original, "event_id": "second-fill"}])

    def test_explicit_active_id_cannot_hide_a_conflicting_fill(self):
        with self.assertRaises(ValueError):
            resolve_published_broker_fill(self.trade, [{**self.trade, "price": 9, "execution_status": "EXECUTED"}])


class AccountFactConsumptionContractTests(unittest.TestCase):
    def test_screenshot_aliases_are_normalized_into_latest_canonical_fact(self):
        request = {
            "source": "CHATGPT_USER_BROKER_SCREENSHOT",
            "submitted_at_beijing": "2026-10-22T18:34:15+08:00",
        }
        supplied = {
            "total_assets": 100.0,
            "available_cash": 60.0,
            "securities_market_value": 40.0,
            "positions": [{"code": "159941", "quantity": 10}],
        }
        normalized, moved = normalize_broker_account_fact_ingress(request, supplied)
        self.assertEqual(moved, 0)
        self.assertEqual(normalized["total_asset"], 100.0)
        self.assertEqual(normalized["cash"], 60.0)
        self.assertEqual(normalized["stock_market_value"], 40.0)
        self.assertEqual(normalized["updated_at"], "2026-10-22T18:34:15+08:00")

    def test_formal_workflow_does_not_scan_or_bind_historical_screenshot_requests(self):
        workflow = Path(".github/workflows/market-snapshot.yml").read_text(encoding="utf-8")
        self.assertNotIn("newest unconsumed screenshot", workflow)
        self.assertNotIn("ACCOUNT_SYNC_REQUEST_FILE", workflow)

    def test_maintenance_receipt_fixture_is_request_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            request = root / "requests/live_snapshot/broker.json"
            state = root / "data/state"
            request.parent.mkdir(parents=True)
            state.mkdir(parents=True)
            fact = {
                "updated_at": "2026-10-22T18:34:15+08:00",
                "total_asset": 100.0,
                "cash": 60.0,
                "stock_market_value": 40.0,
                "positions": [{"code": "159941", "quantity": 10}],
            }
            request.write_text(json.dumps({"account_fact": fact}), encoding="utf-8")
            (state / "account_fact.json").write_text(json.dumps(fact), encoding="utf-8")
            self.assertTrue(request.exists())



    def test_floating_pnl_alias_updates_canonical_account_holding_pnl(self):
        request = {
            "source": "CHATGPT_USER_BROKER_SCREENSHOT",
            "submitted_at_beijing": "2026-10-30T15:17:00+08:00",
        }
        supplied = {
            "total_assets": 171134.27,
            "available_cash": 115294.47,
            "securities_market_value": 55839.80,
            "floating_pnl": 353.40,
            "positions": [{"code": "159941", "quantity": 12200, "asset_type": "ETF"}],
        }
        normalized, moved = normalize_broker_account_fact_ingress(request, supplied)
        self.assertEqual(moved, 0)
        self.assertEqual(normalized["holding_pnl"], 353.40)
        self.assertEqual(normalized["floating_pnl"], 353.40)

    def test_explicit_holding_pnl_takes_precedence_over_floating_pnl_alias(self):
        request = {
            "source": "CHATGPT_USER_BROKER_SCREENSHOT",
            "submitted_at_beijing": "2026-10-30T15:17:00+08:00",
        }
        supplied = {"holding_pnl": 320.0, "floating_pnl": 353.40}
        normalized, _ = normalize_broker_account_fact_ingress(request, supplied)
        self.assertEqual(normalized["holding_pnl"], 320.0)


    def test_receipt_accepts_canonical_convertible_bond_alias(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            request = root / "requests/live_snapshot/broker.json"
            state = root / "data/state"
            request.parent.mkdir(parents=True)
            state.mkdir(parents=True)
            supplied = {
                "updated_at": "2026-11-04T15:00:00+08:00",
                "total_asset": 171685.07,
                "stock_market_value": 56390.6,
                "cash": 115294.47,
                "positions": [{
                    "code": "127118",
                    "quantity": 10,
                    "asset_type": "CONVERTIBLE_BOND",
                    "security_type": "CONVERTIBLE_BOND",
                }],
            }
            canonical = {
                **supplied,
                "positions": [{
                    "code": "127118",
                    "quantity": 10,
                    "asset_type": "OTHER",
                    "security_type": "CONVERTIBLE_BOND",
                }],
            }
            request.write_text(json.dumps({"account_fact": supplied}), encoding="utf-8")
            (state / "account_fact.json").write_text(json.dumps(canonical), encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    "scripts/record_account_sync_maintenance.py",
                    "--root", str(root),
                    "--request-id", "broker",
                    "--request-path", "requests/live_snapshot/broker.json",
                    "--owner-outcome", "success",
                    "--projection-outcome", "success",
                    "--execution-quality-outcome", "success",
                    "--run-id", "1",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            # The account fact matches, but this isolated fixture has no
            # CURRENT/Dashboard/lifecycle projections, so full acceptance fails.
            self.assertNotEqual(result.returncode, 0)
            health = json.loads((state / "maintenance_health.json").read_text(encoding="utf-8"))
            self.assertEqual(health["status"], "MAINTENANCE_INCOMPLETE")
            self.assertEqual(health["account_sync"]["status"], "PASS")
            self.assertEqual(health["account_sync"]["readback_status"], "CONFIRMED")


    def test_non_account_maintenance_does_not_overwrite_account_sync_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            request = root / "requests/live_snapshot/system-review.json"
            state = root / "data/state"
            request.parent.mkdir(parents=True)
            state.mkdir(parents=True)
            request.write_text(json.dumps({"request_id": "system-review"}), encoding="utf-8")
            previous = {
                "status": "PASS",
                "account_sync": {
                    "request_id": "broker-close",
                    "status": "PASS",
                    "readback_status": "CONFIRMED",
                    "canonical_fact_persisted": True,
                },
            }
            (state / "maintenance_health.json").write_text(
                json.dumps(previous), encoding="utf-8"
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "scripts/record_account_sync_maintenance.py",
                    "--root", str(root),
                    "--request-id", "system-review",
                    "--request-path", "requests/live_snapshot/system-review.json",
                    "--owner-outcome", "success",
                    "--run-id", "2",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            health = json.loads(
                (state / "maintenance_health.json").read_text(encoding="utf-8")
            )
            self.assertEqual(health["account_sync"]["request_id"], "broker-close")
            self.assertEqual(health["account_sync"]["status"], "PASS")
            self.assertEqual(
                health["last_non_account_maintenance"]["request_id"], "system-review"
            )


class AccountSyncFailureClosureTests(unittest.TestCase):
    def test_trade_only_cannot_pass_without_exact_event_or_projection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "data/state"
            state.mkdir(parents=True)
            request = root / "request.json"
            trade = {"event_id": "missing", "code": "159001", "side": "BUY", "quantity": 100,
                     "price": 1, "executed_at_beijing": "2026-12-31T10:00:00+08:00"}
            request.write_text(json.dumps({"request_type": "TRADE_FACT_REFRESH",
                "account_fact": {"confirmed_trades": [trade]}}))
            (state / "account_fact.json").write_text(json.dumps({"positions": []}))
            result = subprocess.run([sys.executable, "scripts/record_account_sync_maintenance.py",
                "--root", str(root), "--request-id", "r", "--request-path", "request.json",
                "--owner-outcome", "success", "--trade-only", "true", "--projection-outcome", "failure",
                "--execution-quality-outcome", "failure", "--run-id", "1"], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            health = json.loads((state / "maintenance_health.json").read_text())
            self.assertEqual(health["account_sync"]["readback_status"], "FAILED")
            self.assertFalse(health["account_sync"]["canonical_fact_persisted"])

    def test_position_quantity_is_actually_compared(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "data/state"
            state.mkdir(parents=True)
            (root / "request.json").write_text(json.dumps({"account_fact": {
                "positions": [{"code": "159001", "quantity": 200}]}}))
            (state / "account_fact.json").write_text(json.dumps({"positions": [{"code": "159001", "quantity": 100}]}))
            result = subprocess.run([sys.executable, "scripts/record_account_sync_maintenance.py",
                "--root", str(root), "--request-id", "r", "--request-path", "request.json",
                "--owner-outcome", "success", "--projection-outcome", "success",
                "--execution-quality-outcome", "success", "--run-id", "1"], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            health = json.loads((state / "maintenance_health.json").read_text())
            self.assertEqual(health["account_sync"]["readback_status"], "FAILED")


if __name__ == "__main__":
    unittest.main()
