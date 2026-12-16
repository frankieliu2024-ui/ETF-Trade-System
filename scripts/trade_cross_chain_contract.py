from __future__ import annotations

from typing import Any


REQUIRED_EVENT_FIELDS = (
    "event_id",
    "code",
    "side",
    "quantity",
    "amount",
    "executed_at_beijing",
    "execution_status",
)


def validate_trade_cross_chain(event: dict[str, Any]) -> dict[str, Any]:
    missing = [key for key in REQUIRED_EVENT_FIELDS if event.get(key) in (None, "")]
    missing += [
        key for key in ("case_state", "lifecycle_status", "fixed_ratio_baseline_status")
        if event.get(key) in (None, "")
    ]
    if missing:
        event["cross_chain_status"] = "RECONCILIATION_PENDING"
        event["cross_chain_missing_fields"] = sorted(set(missing))
    else:
        event["cross_chain_status"] = "READY_FOR_MARKET_SNAPSHOT_AND_FORMAL_DECISION"
        event["cross_chain_missing_fields"] = []
    event["cross_chain_account_fact_status"] = "TRADE_FACT_CONFIRMED_PENDING_FULL_ACCOUNT"
    event["cross_chain_market_snapshot_status"] = "REQUIRED_BY_EXISTING_OWNER"
    event["cross_chain_formal_decision_consumption"] = "PENDING_NEXT_FORMAL_DECISION"
    return event
