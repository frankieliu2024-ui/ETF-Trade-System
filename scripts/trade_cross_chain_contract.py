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


# Attribution evidence is supplied by the user, never inferred from a
# coincident symbol/time or from the existence of a recommendation.
TRADE_REFERENCE_FIELDS = (
    "formal_decision_reference", "decision_reference", "linked_decision_reference",
    "linked_formal_decisions", "linked_decision_id", "decision_id",
    "decision_attribution_basis", "decision_attribution_evidence",
)


def merge_trade_reference_evidence(target: dict, source: dict) -> dict:
    """Keep explicit evidence when the same broker fill appears in two envelopes."""
    merged = dict(target)
    for key in TRADE_REFERENCE_FIELDS:
        value = source.get(key)
        if value in (None, "", []):
            continue
        prior = merged.get(key)
        if prior not in (None, "", []) and prior != value:
            raise ValueError(f"conflicting broker trade attribution evidence: {key}")
        merged[key] = value
    return merged


def is_confirmed_independent_trade(event: dict) -> bool:
    """An absent reference is not proof that a trade was independent."""
    return (
        str(event.get("decision_attribution_basis") or "").upper() == "USER_CONFIRMED_INDEPENDENT"
        and bool(str(event.get("decision_attribution_evidence") or "").strip())
        and not any(event.get(k) for k in TRADE_REFERENCE_FIELDS[:6])
    )
