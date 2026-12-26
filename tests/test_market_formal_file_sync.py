import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from process_state_sync_request import archive_trade_timing
from formal_file_mutation_gateway import upsert_managed_line
from sync_formal_files import build_archive_fact_block, canonical_risk, normalize_dashboard_projection, replace_block, update_experience


class FormalFileSyncTests(unittest.TestCase):
    def test_replace_block_is_idempotent(self):
        text = "# Dashboard\n\n<!-- START -->\nold\n<!-- END -->\nbody\n"
        once = replace_block(text, "<!-- START -->", "<!-- END -->", "new")
        twice = replace_block(once, "<!-- START -->", "<!-- END -->", "new")
        self.assertEqual(once, twice)
        self.assertEqual(twice.count("<!-- START -->"), 1)

    def test_confirmed_fee_updates_matching_trade_row_only(self):
        text = (
            "|日期时间|标的|代码|动作|数量|成交价|成交本金|实际费用|资金发生额|备注|\n"
            "|-|-|-|-|-|-|-|-|-|-|\n"
            "|2026-08-25 11:22:34|半导体设备ETF（561980）|561980|卖出|13,000|0.663|8,619.00|待确认|8,619.00|费用未显示|\n"
        )
        account = {"trades": [{
            "trade_time": "2026-08-25T11:22:00+08:00",
            "code": "561980",
            "action": "SELL",
            "quantity": 13000,
            "price": 0.663,
            "fee": 5.0,
            "fee_status": "CONFIRMED",
            "amount": 8614.0,
        }]}
        updated, count = update_experience(text, account)
        self.assertEqual(count, 1)
        self.assertIn("|5.00|8,614.00|", updated)
        self.assertIn("费用已确认", updated)

    def test_no_confirmed_fee_does_not_invent_one(self):
        account = {"trades": [{"code": "513180", "fee_status": "PENDING"}]}
        block = build_archive_fact_block(account)
        self.assertIn("未新增已确认费用", block)
        self.assertNotIn("5.00元", block)

    def test_archive_cash_separates_booked_reserved_and_deployable(self):
        account = {
            "cash": 106997.07, "reserved_cash_for_settlement": 1000,
            "deployable_cash": 105997.07, "available_cash": 106997.07,
        }
        block = build_archive_fact_block(account)
        self.assertIn("账面现金：106,997.07元；待结算锁定资金：1,000.00元；可部署现金：105,997.07元", block)
        self.assertNotIn("可用资金", block)

    def test_archive_does_not_infer_deployable_cash_or_lock(self):
        block = build_archive_fact_block({"cash": 1000})
        self.assertIn("待结算锁定资金：—；可部署现金：—", block)
        block = build_archive_fact_block({"cash": 1000, "reserved_cash_for_settlement": 1000, "deployable_cash": 0})
        self.assertIn("可部署现金：0.00元", block)

    def test_archive_trade_timing_keeps_original_fill_on_late_confirmation(self):
        event = {
            "executed_at_beijing": "2026-12-22T13:06:35+08:00",
            "confirmed_at_beijing": "2026-12-24T17:09:00+08:00",
        }
        rendered = "- " + archive_trade_timing(event) + "：工程机械ETF"
        self.assertEqual(rendered, "- 成交时间 2026-12-22T13:06:35+08:00（确认时间 2026-12-24T17:09:00+08:00）：工程机械ETF")
        start, end = "<!-- START -->", "<!-- END -->"
        legacy = f"{start}\nbroker-event｜- 2026-12-24T17:09:00+08:00：工程机械ETF\n{end}\n"
        updated = upsert_managed_line(legacy, start, end, "broker-event", rendered)
        self.assertEqual(updated, upsert_managed_line(updated, start, end, "broker-event", rendered))
        self.assertEqual(updated.count("broker-event｜"), 1)

    def test_archive_trade_confirmation_does_not_prove_fill_time(self):
        stamp = "2026-12-24T17:09:00+08:00"
        for event in ({"confirmed_at_beijing": stamp}, {"confirmed_at_beijing": stamp, "executed_at_beijing": stamp}):
            with self.subTest(event=event):
                self.assertEqual(archive_trade_timing(event), f"成交时间 未独立确认（确认时间 {stamp}）")

    def test_legacy_current_structure_is_neutralized(self):
        text = "|ETF层当前结构|持仓ETF：旧持仓；观察ETF：电网设备ETF（159326）|\n"
        normalized = normalize_dashboard_projection(text)
        self.assertIn("canonical account projection", normalized)
        self.assertNotIn("观察ETF：电网设备ETF（159326）", normalized)

    def test_risk_rejects_known_net_only_without_valuation_cutoff(self):
        self.assertIsNone(canonical_risk({"summary": {"known_net_current_strategy_return_pct": -8.3}}))

    def test_risk_accepts_existing_gross_replay_cutoff(self):
        self.assertEqual(
            canonical_risk(
                {
                    "replay_cutoff": "2026-10-16",
                    "summary": {"current_strategy_return_pct_gross": -8.3},
                }
            ),
            -8.3,
        )


if __name__ == "__main__":
    unittest.main()
