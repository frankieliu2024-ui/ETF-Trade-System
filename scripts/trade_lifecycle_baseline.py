from __future__ import annotations

from datetime import datetime
from typing import Any


TRIAL_LIFECYCLES = {"Trial", "Trial已执行", "ACTIVE_TRIAL"}
CONFIRM_LIFECYCLES = {"Confirm", "Confirm已执行", "CONFIRM"}


def initialize_trade_lifecycle_baseline(event: dict[str, Any]) -> dict[str, Any]:
    """Persist deterministic lifecycle and fixed-ratio baseline metadata."""
    lifecycle = str(event.get("lifecycle") or "").strip()
    executed_at = str(
        event.get("executed_at_beijing")
        or event.get("confirmed_at_beijing")
        or ""
    ).strip()
    if lifecycle in TRIAL_LIFECYCLES:
        event["lifecycle_start_at_beijing"] = executed_at
        event["lifecycle_status"] = "ACTIVE_TRIAL"
        event["trial_t_plus_3_deadline"] = executed_at[:10] if executed_at else ""
        event["trial_decision_status"] = "PENDING_T_PLUS_3_DECISION"
    elif lifecycle in CONFIRM_LIFECYCLES:
        event["lifecycle_start_at_beijing"] = executed_at
        event["lifecycle_status"] = "ACTIVE_CONFIRM"
        event["trial_decision_status"] = "NOT_APPLICABLE"
    else:
        event.setdefault("lifecycle_status", "NOT_CLASSIFIED")
        event.setdefault("trial_decision_status", "NOT_CLASSIFIED")

    if str(event.get("side") or "").upper() == "BUY":
        event["fixed_ratio_baseline_status"] = "RESET_FROM_CONFIRMED_BUY"
        event["fixed_ratio_baseline_price"] = event.get("price")
        event["fixed_ratio_baseline_quantity"] = event.get("quantity")
        event["fixed_ratio_protection_started"] = False
        event["fixed_ratio_peak_return_pct"] = None
        event["fixed_ratio_return_status"] = "PENDING_MARKET_SNAPSHOT"
    else:
        event.setdefault("fixed_ratio_baseline_status", "PRESERVE_EXISTING_CYCLE")
    event["lifecycle_baseline_recorded_at_beijing"] = (
        executed_at or datetime.now().astimezone().isoformat(timespec="seconds")
    )
    return event
