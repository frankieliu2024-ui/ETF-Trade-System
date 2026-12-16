from __future__ import annotations

from datetime import datetime
from typing import Any


def classify_trade_case_state(event: dict[str, Any]) -> dict[str, Any]:
    """Attach an explicit case state without inventing a CASE identity."""
    linked = str(event.get("linked_decision_id") or "").strip()
    existing = str(event.get("case_id") or "").strip()
    lifecycle = str(event.get("lifecycle") or "").strip()
    if existing:
        state = "CASE_CONTINUATION" if lifecycle else "CASE_OPEN"
    elif linked and lifecycle in {"Trial", "Confirm", "Trial已执行", "Confirm已执行"}:
        state = "CASE_OPEN_PENDING_FORMAL_REVIEW"
    elif linked:
        state = "CASE_ATTRIBUTION_PENDING"
    else:
        state = "CASE_ATTRIBUTION_PENDING"
    event["case_state"] = state
    event["case_identity_status"] = "BOUND" if existing else "NOT_YET_BOUND"
    event["case_binding_reason"] = (
        "existing_case_id"
        if existing
        else "explicit_decision_link_pending_formal_case_mapping"
        if linked
        else "no_formal_decision_link"
    )
    event["case_last_transition_at_beijing"] = (
        event.get("confirmed_at_beijing")
        or event.get("executed_at_beijing")
        or datetime.now().astimezone().isoformat(timespec="seconds")
    )
    return event
