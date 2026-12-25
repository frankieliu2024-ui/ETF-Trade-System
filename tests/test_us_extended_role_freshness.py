import unittest
import unittest.mock
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.check_system_consistency_core import validate_us_extended_live_freshness
from scripts import check_system_consistency as consistency
from scripts import build_us_extended_hours_context as producer
from scripts import build_overseas_context as overseas
from scripts import market_quote_router as router
from scripts.us_equity_session import us_equity_phase

NY = ZoneInfo("America/New_York")


def ts(local_iso: str) -> int:
    return int(datetime.fromisoformat(local_iso).replace(tzinfo=NY).astimezone(timezone.utc).timestamp())


def record(role, local_iso, *, freshness="FRESH", quality="PASS", conditional=False):
    return {
        "reference_role": role,
        "conditional_industry_object": conditional,
        "quality_status": quality,
        "freshness_status": freshness,
        "latest": {"timestamp": ts(local_iso)},
    }


class UsExtendedRoleFreshnessTests(unittest.TestCase):
    def context(self, **objects):
        return {"objects": objects}

    def test_christmas_close_is_shared_by_producers_router_and_validator(self):
        now = datetime.fromisoformat("2026-12-25T10:10:00-05:00")
        cash = record("FORMAL_US_CASH_INDEX", "2026-12-24T12:55:00", freshness="STALE")
        self.assertEqual(us_equity_phase(now), "OFF_SESSION")
        self.assertEqual(producer.session_for_et(now), "OFF_SESSION")
        self.assertEqual(overseas.market_phase("America/New_York", now), "CLOSED")
        self.assertEqual(router.market_phase("US", now), "OFF_SESSION")
        self.assertTrue(validate_us_extended_live_freshness(self.context(NDX=cash), now, 900)[0])
        previous = {**cash["latest"], "session": "REGULAR"}
        self.assertEqual(producer.classify_freshness(previous, now, 900, 1500)[1], "PREVIOUS_SESSION_REFERENCE")

    def test_early_close_changes_required_objects_without_opening_overnight(self):
        cash_end = datetime.fromisoformat("2026-12-24T13:00:00-05:00")
        self.assertEqual(us_equity_phase(cash_end), "POST_MARKET")
        self.assertEqual(us_equity_phase(datetime.fromisoformat("2026-12-24T12:59:59-05:00")), "REGULAR")
        self.assertEqual(us_equity_phase(datetime.fromisoformat("2026-12-24T17:00:00-05:00")), "OFF_SESSION")
        self.assertEqual(us_equity_phase(datetime.fromisoformat("2026-12-27T21:05:00-05:00")), "OFF_SESSION")
        now = datetime.fromisoformat("2026-12-24T13:10:00-05:00")
        ctx = self.context(
            QQQ=record("NASDAQ100_EXTENDED_HOURS_PROXY", "2026-12-24T13:05:00"),
            SOXX=record("SEMICONDUCTOR_EXTENDED_HOURS_PROXY", "2026-12-24T13:05:00"),
            NDX=record("FORMAL_US_CASH_INDEX", "2026-12-24T12:55:00", freshness="STALE"),
        )
        self.assertTrue(validate_us_extended_live_freshness(ctx, now, 900)[0])

    def test_open_day_missing_or_future_cash_quote_is_not_observability_only(self):
        now = datetime.fromisoformat("2026-12-28T10:30:00-05:00")
        ndx = record("FORMAL_US_CASH_INDEX", "2026-12-28T10:25:00")
        sox = record("FORMAL_US_CASH_INDEX", "2026-12-28T10:25:00")
        for ctx in (
            self.context(NDX=ndx),
            self.context(NDX=ndx, SOX=record("FORMAL_US_CASH_INDEX", "2026-12-28T10:30:10")),
            self.context(NDX=ndx, SOX=record("FORMAL_US_CASH_INDEX", "2026-12-24T12:55:00",
                                           freshness="PREVIOUS_SESSION_REFERENCE")),
        ):
            with self.subTest(ctx=ctx):
                ok, detail = validate_us_extended_live_freshness(ctx, now, 900)
                self.assertFalse(ok)
                report = {"status": "FAIL", "checks": [{"name": "us_extended:live_freshness", "status": "FAIL", "detail": detail}],
                          "errors": [f"us_extended:live_freshness: {detail}"], "warnings": []}
                consistency._normalize_us_phase_freshness(report)
                self.assertEqual(report["checks"][0]["status"], "FAIL")
        self.assertTrue(validate_us_extended_live_freshness(self.context(NDX=ndx, SOX=sox), now, 900)[0])

    def test_missing_cash_source_and_degraded_proxy_do_not_become_live_evidence(self):
        now = datetime.fromisoformat("2026-12-28T08:10:00-05:00")
        proxy = {**record("NASDAQ100_EXTENDED_HOURS_PROXY", "2026-12-28T08:05:00", freshness="STALE"),
                 "latest": {"close": 100, "as_of_beijing": "2026-12-28T21:05:00+08:00"}}
        routed = router._latest_overseas_record("NDX", "US", "PRE_MARKET", {}, {"objects": {"QQQ": proxy}})
        quote = router._row_quote(routed, "US", router.route("US", now=now), now)
        self.assertEqual(quote["freshness"], "STALE")
        self.assertFalse(quote["direct_quote"])
        injected = {"timestamp": ts("2026-12-25T10:00:00"), "session": "OFF_SESSION"}
        self.assertEqual(producer.classify_freshness(
            injected, datetime.fromisoformat("2026-12-25T10:02:00-05:00"), 900, 1500,
        )[:2], ("DEGRADED", "UNKNOWN"))

    def test_unverified_weekday_is_not_mislabeled_closed(self):
        now = datetime.fromisoformat("2026-12-28T10:30:00-05:00")
        with TemporaryDirectory() as d:
            self.assertEqual(us_equity_phase(now, Path(d)), "UNKNOWN")
        future = datetime.fromisoformat("2028-01-03T10:30:00-05:00")
        self.assertFalse(validate_us_extended_live_freshness({}, future, 900)[0])

    def test_premarket_uses_proxies_and_accepts_prior_cash_index_reference(self):
        now = datetime.fromisoformat("2026-09-21T08:10:00-04:00")
        ctx = self.context(
            QQQ=record("NASDAQ100_EXTENDED_HOURS_PROXY", "2026-09-21T08:05:00"),
            SOXX=record("SEMICONDUCTOR_EXTENDED_HOURS_PROXY", "2026-09-21T08:05:00"),
            NDX=record("FORMAL_US_CASH_INDEX", "2026-09-18T16:00:00", freshness="PREVIOUS_SESSION_REFERENCE"),
            SOX=record("FORMAL_US_CASH_INDEX", "2026-09-18T16:00:00", freshness="PREVIOUS_SESSION_REFERENCE"),
        )
        self.assertTrue(validate_us_extended_live_freshness(ctx, now.astimezone(timezone.utc), 900)[0])

    def test_premarket_stale_required_proxy_fails(self):
        now = datetime.fromisoformat("2026-09-21T08:30:00-04:00")
        ctx = self.context(
            QQQ=record("NASDAQ100_EXTENDED_HOURS_PROXY", "2026-09-21T08:00:00", freshness="STALE"),
            SOXX=record("SEMICONDUCTOR_EXTENDED_HOURS_PROXY", "2026-09-21T08:25:00"),
        )
        self.assertFalse(validate_us_extended_live_freshness(ctx, now.astimezone(timezone.utc), 900)[0])

    def test_regular_requires_fresh_cash_indices(self):
        now = datetime.fromisoformat("2026-09-21T10:30:00-04:00")
        ctx = self.context(
            QQQ=record("NASDAQ100_EXTENDED_HOURS_PROXY", "2026-09-21T08:00:00", freshness="STALE"),
            SOXX=record("SEMICONDUCTOR_EXTENDED_HOURS_PROXY", "2026-09-21T08:00:00", freshness="STALE"),
            NDX=record("FORMAL_US_CASH_INDEX", "2026-09-21T10:25:00"),
            SOX=record("FORMAL_US_CASH_INDEX", "2026-09-21T09:00:00", freshness="STALE"),
        )
        self.assertFalse(validate_us_extended_live_freshness(ctx, now.astimezone(timezone.utc), 900)[0])

    def test_postmarket_uses_extended_proxies(self):
        now = datetime.fromisoformat("2026-09-21T17:10:00-04:00")
        ctx = self.context(
            QQQ=record("NASDAQ100_EXTENDED_HOURS_PROXY", "2026-09-21T17:05:00"),
            SOXX=record("SEMICONDUCTOR_EXTENDED_HOURS_PROXY", "2026-09-21T17:05:00"),
            NDX=record("FORMAL_US_CASH_INDEX", "2026-09-21T16:00:00", freshness="SESSION_REFERENCE"),
            SOX=record("FORMAL_US_CASH_INDEX", "2026-09-21T16:00:00", freshness="SESSION_REFERENCE"),
        )
        self.assertTrue(validate_us_extended_live_freshness(ctx, now.astimezone(timezone.utc), 900)[0])

    def test_conditional_industry_object_is_required_when_present(self):
        now = datetime.fromisoformat("2026-09-21T08:10:00-04:00")
        ctx = self.context(
            QQQ=record("NASDAQ100_EXTENDED_HOURS_PROXY", "2026-09-21T08:05:00"),
            SOXX=record("SEMICONDUCTOR_EXTENDED_HOURS_PROXY", "2026-09-21T08:05:00"),
            NVDA=record("CONDITIONAL_US_INDUSTRY_STOCK", "2026-09-21T07:00:00", freshness="STALE", conditional=True),
        )
        self.assertFalse(validate_us_extended_live_freshness(ctx, now.astimezone(timezone.utc), 900)[0])


    def test_pure_role_aware_pulse_age_is_observability_warning(self):
        detail = "phase=PRE_MARKET required=['QQQ', 'SOXX'] failures=['QQQ:NASDAQ100_EXTENDED_HOURS_PROXY:age=1198:freshness=FRESH', 'SOXX:SEMICONDUCTOR_EXTENDED_HOURS_PROXY:age=1198:freshness=FRESH'] limit=900"
        report = {"checks": [{"name": "us_extended:live_freshness", "status": "FAIL", "detail": detail}], "errors": ["us_extended:live_freshness: " + detail], "warnings": []}
        with unittest.mock.patch.object(consistency, "_read_json", return_value={"objects": {}}):
            consistency._normalize_us_phase_freshness(report)
        self.assertEqual(report["checks"][0]["status"], "WARNING")
        self.assertEqual(report["hard_error_count"], 0)

    def test_all_proxy_stale_is_observability_warning(self):
        detail = "phase=PRE_MARKET required=['QQQ', 'SOXX'] failures=['QQQ:NASDAQ100_EXTENDED_HOURS_PROXY:age=1198:freshness=STALE'] limit=900"
        report = {"checks": [{"name": "us_extended:live_freshness", "status": "FAIL", "detail": detail}], "errors": ["us_extended:live_freshness: " + detail], "warnings": []}
        with unittest.mock.patch.object(consistency, "_read_json", return_value={"objects": {}}):
            consistency._normalize_us_phase_freshness(report)
        self.assertEqual(report["checks"][0]["status"], "WARNING")
        self.assertEqual(report["hard_error_count"], 0)

    def test_previous_session_reference_is_observability_warning(self):
        detail = "phase=PRE_MARKET required=['QQQ', 'SOXX'] failures=['QQQ:NASDAQ100_EXTENDED_HOURS_PROXY:age=29730:freshness=PREVIOUS_SESSION_REFERENCE', 'SOXX:SEMICONDUCTOR_EXTENDED_HOURS_PROXY:age=29734:freshness=PREVIOUS_SESSION_REFERENCE'] limit=900"
        report = {"checks": [{"name": "us_extended:live_freshness", "status": "FAIL", "detail": detail}], "errors": ["us_extended:live_freshness: " + detail], "warnings": []}
        with unittest.mock.patch.object(consistency, "_read_json", return_value={"objects": {}}):
            consistency._normalize_us_phase_freshness(report)
        self.assertEqual(report["checks"][0]["status"], "WARNING")
        self.assertEqual(report["hard_error_count"], 0)
        self.assertIn("previous_session_reference", report["warnings"][-1])

    def test_missing_role_aware_proxy_remains_hard_failure(self):
        detail = "phase=PRE_MARKET required=[] failures=[] limit=900"
        report = {"checks": [{"name": "us_extended:live_freshness", "status": "FAIL", "detail": detail}], "errors": ["us_extended:live_freshness: " + detail], "warnings": []}
        with unittest.mock.patch.object(consistency, "_read_json", return_value={"objects": {}}):
            consistency._normalize_us_phase_freshness(report)
        self.assertEqual(report["checks"][0]["status"], "FAIL")


if __name__ == "__main__":
    unittest.main()

