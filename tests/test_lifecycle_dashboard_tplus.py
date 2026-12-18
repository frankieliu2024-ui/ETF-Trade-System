import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.sync_formal_files import render_lifecycle_projection


class LifecycleDashboardTPlusTests(unittest.TestCase):
    def test_dashboard_uses_current_market_date_not_account_update_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projection = {"active_lifecycles": [{"security_name": "通信ETF国泰", "security_code": "515880", "lifecycle": "Trial", "lifecycle_status": "ACTIVE_TRIAL", "start_market_date": "2026-12-17", "current_t_plus": 1, "decision_due": False, "overdue": False}]}
            with patch("scripts.sync_formal_files.build_lifecycle_projection", return_value=projection) as build:
                result = render_lifecycle_projection(root, {"updated_at": "2026-12-17T17:19:00+08:00"})
            build.assert_called_once_with(root)
            self.assertIn("2026-12-17|T+1|", result)

    def test_dashboard_does_not_turn_missing_tplus_into_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projection = {"active_lifecycles": [{"security_name": "通信ETF国泰", "security_code": "515880", "lifecycle": "Trial", "lifecycle_status": "ACTIVE_TRIAL", "start_market_date": "2026-12-17", "current_t_plus": None, "decision_due": False, "overdue": False}]}
            with patch("scripts.sync_formal_files.build_lifecycle_projection", return_value=projection):
                result = render_lifecycle_projection(root, {})
            self.assertIn("2026-12-17|T+未计算|", result)
            self.assertNotIn("2026-12-17|T+0|", result)


if __name__ == "__main__":
    unittest.main()
