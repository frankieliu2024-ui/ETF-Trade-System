import unittest

from scripts.validate_stock_projection_batch import validate_projection


class ValidateStockProjectionBatchTests(unittest.TestCase):
    snapshot_path = "data/market/snapshots/test.json"

    def fixtures(self, expected_codes=None, quality="EMPTY", objects=None, detected=None):
        expected_codes = set(expected_codes or set())
        current = {"latest_snapshot": self.snapshot_path, "market_date": "2026-12-16"}
        health = {"workflow_run_id": "run-1"}
        stock_context = {
            "source_market_snapshot": self.snapshot_path,
            "default_stock_layer": {
                "detected_non_etf_stocks": [
                    {"code": code, "quantity": 100} for code in (
                        sorted(expected_codes) if detected is None else detected
                    )
                ]
            },
        }
        market = {
            "source_market_snapshot": self.snapshot_path,
            "source_workflow_run_id": "run-1",
            "quality_status": quality,
            "objects": objects if objects is not None else {
                code: {"as_of_beijing": "2026-12-16T15:00:00+08:00"}
                for code in expected_codes
            },
        }
        snapshot = {"market_date": "2026-12-16"}
        account = {"status": "VALID", "positions": []}
        return current, health, stock_context, market, snapshot, account, expected_codes

    def validate(self, fixtures):
        return validate_projection(*fixtures)

    def test_valid_zero_stock_membership_passes_as_empty(self):
        result = self.validate(self.fixtures())
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["object_count"], 0)
        self.assertEqual(result["expected_object_count"], 0)

    def test_invalid_account_fact_does_not_authorize_empty_projection(self):
        fixtures = self.fixtures()
        fixtures[5]["status"] = "INVALID"
        with self.assertRaisesRegex(ValueError, "account fact is not VALID"):
            self.validate(fixtures)

    def test_missing_account_positions_do_not_authorize_empty_projection(self):
        fixtures = self.fixtures()
        fixtures[5].pop("positions")
        with self.assertRaisesRegex(ValueError, "account fact positions"):
            self.validate(fixtures)

    def test_empty_projection_fails_when_account_stock_is_expected(self):
        fixtures = self.fixtures({"603618"}, quality="EMPTY", objects={})
        with self.assertRaisesRegex(ValueError, "coverage mismatch"):
            self.validate(fixtures)

    def test_extra_projection_fails_when_no_account_stock_is_expected(self):
        fixtures = self.fixtures(
            set(),
            quality="PASS",
            objects={"603618": {"as_of_beijing": "2026-12-16T15:00:00+08:00"}},
        )
        with self.assertRaisesRegex(ValueError, "coverage mismatch"):
            self.validate(fixtures)

    def test_zero_stock_membership_requires_empty_quality(self):
        fixtures = self.fixtures(set(), quality="PASS", objects={})
        with self.assertRaisesRegex(ValueError, "quality_status=EMPTY"):
            self.validate(fixtures)

    def test_nonempty_projection_passes_when_membership_and_time_align(self):
        fixtures = self.fixtures({"603618"}, quality="PASS")
        result = self.validate(fixtures)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["object_count"], 1)

    def test_stock_context_membership_must_match_account_membership(self):
        fixtures = self.fixtures({"603618"}, quality="PASS", detected=[])
        with self.assertRaisesRegex(ValueError, "stock_context account membership mismatch"):
            self.validate(fixtures)

    def test_source_snapshot_mismatch_fails(self):
        fixtures = self.fixtures()
        fixtures[3]["source_market_snapshot"] = "data/market/snapshots/old.json"
        with self.assertRaisesRegex(ValueError, "not bound to CURRENT"):
            self.validate(fixtures)

    def test_workflow_run_mismatch_fails(self):
        fixtures = self.fixtures()
        fixtures[3]["source_workflow_run_id"] = "run-old"
        with self.assertRaisesRegex(ValueError, "workflow_run_id mismatch"):
            self.validate(fixtures)

    def test_nonempty_quote_must_match_snapshot_market_date(self):
        fixtures = self.fixtures(
            {"603618"},
            quality="PASS",
            objects={"603618": {"as_of_beijing": "2026-12-15T15:00:00+08:00"}},
        )
        with self.assertRaisesRegex(ValueError, "not aligned"):
            self.validate(fixtures)


if __name__ == "__main__":
    unittest.main()
