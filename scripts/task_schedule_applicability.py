"""Read-only scheduled-entry applicability. No business writes or notifications.

A platform can start a few minutes before its nominal slot. Only validate a
slot when the actual scheduled occurrence supplies it; never infer entry mode
or slot from a wall clock, a snapshot date, or a report title.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BEIJING = timezone(timedelta(hours=8))
CALENDAR = "config/market/a_share_trading_calendar_2026.json"
PROTOCOL = "config/maintenance/task_entry_scheduling_protocol.json"
MANUAL = {"MANUAL_CONVERSATION", "MANUAL_SCHEDULED_TASK"}
AUTO = "AUTOMATIC_SCHEDULED_TASK"


def assess(payload: dict[str, Any], calendar: dict[str, Any],
           protocol: dict[str, Any]) -> dict[str, str]:
    """Only a confirmed automatic, inapplicable occurrence is a SKIP.

    UNKNOWN is not a holiday and is not permission to relabel a manual run.
    System Review retains its existing task-specific daily/weekly contract.
    """
    def result(status: str, reason: str) -> dict[str, str]:
        return {"status": status, "reason": reason}

    report = str(payload.get("report_type") or "").strip().upper()
    task_ids = {"ETF_FORMAL_DECISION": "ETF_FORMAL_DECISION",
                "ETF_TRADE_REVIEW": "ETF_TRADE_REVIEW"}
    if report not in task_ids:
        return result("DEFER", "task_keeps_existing_contract")
    task = next((t for t in protocol.get("tasks", [])
                 if t.get("id") == task_ids[report]), None)
    if not task:
        return result("UNKNOWN", "task_contract_unavailable")
    sources = {str(v.get("source") or "").upper(): (t["id"], str(v.get("entry_mode") or "").upper())
               for t in protocol.get("tasks", []) for v in t.get("entry_modes", {}).values()}
    mode = str(payload.get("entry_mode") or "").strip().upper()
    observed_sources = {sources[s] for key in ("source", "formal_entry_source")
                        if (s := str(payload.get(key) or "").strip().upper()) in sources}
    if any(task_id != task["id"] for task_id, _ in observed_sources):
        return result("UNKNOWN", "entry_identity_conflict")
    observed = {mode_value for _, mode_value in observed_sources}
    if len(observed) > 1 or (mode and observed and mode not in observed):
        return result("UNKNOWN", "entry_identity_conflict")
    if not mode and len(observed) == 1:
        mode = next(iter(observed))
    if mode in MANUAL:
        return result("RUN", "manual_entry")
    if mode != AUTO:
        return result("UNKNOWN", "entry_mode_unconfirmed")

    stamp = str(payload.get("requested_at_beijing") or payload.get("runtime_now") or "")
    try:
        dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ValueError("timezone required")
        day = dt.astimezone(BEIJING).date()
    except (ValueError, TypeError):
        return result("UNKNOWN", "runtime_date_unconfirmed")
    rule = task.get("automatic_day_rule")
    slot = str(payload.get("scheduled_node") or "").strip()
    # The weekly Sunday review is a distinct, valid node even on a holiday.
    if rule == "A_SHARE_TRADING_DAY_OR_SUNDAY_WEEKLY" and day.weekday() == 6:
        if slot and slot != "20:30":
            return result("SKIP", "automatic_node_not_registered")
        return result("RUN", "sunday_weekly_review")
    if rule not in {"A_SHARE_TRADING_DAY", "A_SHARE_TRADING_DAY_OR_SUNDAY_WEEKLY"}:
        return result("UNKNOWN", "day_rule_unconfirmed")
    start, end = str(calendar.get("coverage_start") or ""), str(calendar.get("coverage_end") or "")
    if not start or not end or not start <= day.isoformat() <= end:
        return result("UNKNOWN", "calendar_outside_coverage")
    if day.weekday() >= 5 or day.isoformat() in set(calendar.get("closed_dates") or []):
        return result("SKIP", "automatic_daily_node_non_trading_day")

    # A slot is authoritative only when supplied by the scheduler. Do not
    # compare actual start time with the nominal slot: wake-ups can be early.
    if slot and slot not in task.get("automatic_schedule", []):
        return result("SKIP", "automatic_node_not_registered")
    return result("RUN", "automatic_trading_day")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--completion", required=True)
    parser.add_argument("--github-output", default="")
    args = parser.parse_args()
    path = Path(args.completion).resolve()
    # The workflow already validates the exact completion namespace. Never
    # follow arbitrary paths supplied by a payload.
    if path.parent != (ROOT / "requests/live_snapshot").resolve() or not path.name.endswith("__scheduled_review_completion.json"):
        raise SystemExit("completion outside allowed namespace")
    payload = json.loads(path.read_text(encoding="utf-8"))
    calendar = json.loads((ROOT / CALENDAR).read_text(encoding="utf-8"))
    protocol = json.loads((ROOT / PROTOCOL).read_text(encoding="utf-8"))
    verdict = assess(payload, calendar, protocol)
    print(json.dumps(verdict, ensure_ascii=False))
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as out:
            out.write("allowed=" + ("false" if verdict["status"] == "SKIP" else "true") + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
