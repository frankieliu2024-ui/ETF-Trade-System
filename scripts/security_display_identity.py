"""Explicit, evidence-bound display-name corrections; never infer a security by name."""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

TYPE = "SECURITY_DISPLAY_NAME_CORRECTION"


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _safe_id(value: object) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_.+-]+", str(value or "")))


def _validate(root: Path, req: dict) -> dict:
    if (req.get("correction_type") != TYPE
            or req.get("source") != "CHATGPT_USER_CONFIRMED_DISPLAY_NAME"
            or not _safe_id(req.get("request_id"))
            or not _safe_id(req.get("trade_event_id"))
            or not _safe_id(req.get("attribution_request_id"))
            or not re.fullmatch(r"\d{6}", str(req.get("security_code") or ""))
            or not str(req.get("canonical_name") or "").strip()):
        raise ValueError("invalid security display-name correction")
    p = req.get("provenance") or {}
    event_id = req["trade_event_id"]
    if p.get("source_trade") != f"events/trades/{event_id}.json":
        raise ValueError("display-name correction trade provenance mismatch")
    source = str(p.get("source_decision") or "")
    if not re.fullmatch(r"requests/live_snapshot/[A-Za-z0-9_.+-]+__scheduled_review_completion\.json", source):
        raise ValueError("invalid display-name decision source")
    attribution = _read(root / "requests/trade_fact_correction" / (req["attribution_request_id"] + ".json"))
    if (attribution.get("correction_type") != "DECISION_ATTRIBUTION"
            or attribution.get("trade_event_id") != event_id
            or (attribution.get("provenance") or {}).get("source_decision") != source
            or (attribution.get("provenance") or {}).get("parent_request_id") != p.get("parent_request_id")):
        raise ValueError("display-name correction attribution provenance mismatch")
    completion = _read(root / source)
    completion_id = str(completion.get("request_id") or Path(source).name.removesuffix("__scheduled_review_completion.json"))
    if (completion.get("task_name") != "ETF正式决策"
            or completion.get("report_type") != "ETF_FORMAL_DECISION"
            or attribution.get("linked_decision_id") != "FORMAL_COMPLETION:" + completion_id
            or f'{req["canonical_name"]}（{req["security_code"]}）' not in str(completion.get("final_content") or "")):
        raise ValueError("display name is not present in the cited frozen formal decision")
    return req


def corrections(root: Path) -> list[dict]:
    folder = root / "requests/trade_fact_correction"
    result = []
    for path in sorted(folder.glob("*.json")):
        req = _read(path)
        if req.get("correction_type") == TYPE:
            result.append(_validate(root, req))
    return result


def for_attribution(root: Path, request_id: str, event_id: str) -> dict | None:
    matches = [r for r in corrections(root)
               if r["attribution_request_id"] == request_id and r["trade_event_id"] == event_id]
    if len(matches) > 1:
        raise ValueError("ambiguous display-name correction")
    return matches[0] if matches else None


def confirmed_name(root: Path, code: str) -> str:
    names = {r["canonical_name"] for r in corrections(root) if r["security_code"] == str(code)}
    if len(names) > 1:
        raise ValueError("conflicting confirmed security display names")
    return next(iter(names), "")


def normalize_name(root: Path, row: dict) -> dict:
    if not isinstance(row, dict):
        return row
    name = confirmed_name(root, str(row.get("code") or row.get("security_code") or ""))
    if not name or row.get("name") == name:
        return row
    out = dict(row)
    if out.get("name"):
        out.setdefault("broker_display_name", out["name"])
    out["name"] = name
    return out


def corrected_account(root: Path, account: dict, req: dict, attribution: dict) -> dict:
    """Apply only evidence-backed identity/alias projections to the same snapshot."""
    parent_id = str((req.get("provenance") or {}).get("parent_request_id") or "")
    if not _safe_id(parent_id) or account.get("account_snapshot_source_request_id") != parent_id:
        raise ValueError("display-name correction requires the original current account batch")
    source_request = _read(root / "requests/account_sync" / (parent_id + ".json"))
    if source_request.get("request_id") != parent_id:
        raise ValueError("account snapshot source identity mismatch")
    updated = copy.deepcopy(account)
    code, event_id = req["security_code"], req["trade_event_id"]
    positions = [p for p in updated.get("positions", []) if p.get("code") == code]
    trades = [p for p in updated.get("confirmed_trades", []) if p.get("event_id") == event_id]
    if len(positions) != 1 or len(trades) != 1 or trades[0].get("code") != code:
        raise ValueError("display-name correction requires one current position and one confirmed trade")
    for row in positions:
        row.update(normalize_name(root, row))
    for field in ("confirmed_trades", "trades"):
        for row in updated.get(field, []):
            if row.get("event_id") == event_id and row.get("code") == code:
                row.update(normalize_name(root, row))
                row["linked_decision_id"] = attribution["linked_decision_id"]
                row["asset_type"] = "ETF" if positions[0].get("asset_type") in {"ETF", "ETF_FUND"} else row.get("asset_type")

    # A legacy action can retain another decision while pointing at this fill.
    # Repair only that exact execution projection; never promote it to a new action.
    action = updated.get("formal_action") or {}
    if (action.get("last_executed_event_id") == event_id
            or action.get("execution_fact_ref") == f"events/trades/{event_id}.json"):
        from decision_trade_link import _completion_identity_and_time
        source = root / req["provenance"]["source_decision"]
        _, stamp = _completion_identity_and_time(source, _read(source))
        if not stamp:
            raise ValueError("display-name correction lacks formal decision time")
        trade = trades[0]
        lifecycle = str(trade.get("lifecycle") or "")
        side = str(trade.get("side") or "").upper()
        label = ("新建Trial" if side == "BUY" and lifecycle == "Trial"
                 else "升级Confirm" if side == "BUY" and lifecycle == "Confirm"
                 else "全部退出" if side == "SELL" else "")
        updated["formal_action"] = {
            "action": label, "quantity": None, "decision_id": attribution["linked_decision_id"],
            "decision_time": stamp.isoformat(), "source": "CHATGPT_FORMAL_DECISION",
            "lifecycle": lifecycle or None, "applicable_object": code, "validity": "HISTORICAL",
            "current_applicability": "NOT_CURRENT", "decision_status": "HISTORICAL",
            "execution_status": "EXECUTED", "execution_fact_ref": f"events/trades/{event_id}.json",
            "last_executed_event_id": event_id,
            "supersession_reason": "已执行成交的历史归因；不构成当前交易建议",
        }
    from process_state_sync_request import refresh_confirmed_snapshot_metadata
    return refresh_confirmed_snapshot_metadata(updated, source_request["account_fact"], source_request)


def corrected_objects(root: Path, event: dict, attribution: dict) -> tuple[dict, dict, dict] | None:
    req = for_attribution(root, str(attribution["request_id"]), str(event["event_id"]))
    if not req:
        return None
    if (event.get("code") != req["security_code"]
            or event.get("linked_decision_id") != attribution.get("linked_decision_id")):
        raise ValueError("display-name correction event mismatch")
    account = _read(root / "data/state/account_fact.json")
    normalized_event = normalize_name(root, event)
    position = next(p for p in account["positions"] if p.get("code") == req["security_code"])
    if position.get("asset_type") in {"ETF", "ETF_FUND"}:
        if event.get("asset_type") not in (None, "", "ETF", "ETF_FUND"):
            raise ValueError("display-name correction conflicts with explicit asset type")
        normalized_event["asset_type"] = "ETF"
    return normalized_event, corrected_account(root, account, req, attribution), req


def verify_account_name_only(before: dict, after: dict, req: dict | None, root: Path | None = None) -> None:
    """Reject economic changes outside the exact identity and snapshot projections."""
    if not req:
        if before != after:
            raise ValueError("account fact changed without a display-name correction")
        return
    if root is None:
        raise ValueError("account metadata verification requires the repository root")
    attribution = _read(root / "requests/trade_fact_correction" / (req["attribution_request_id"] + ".json"))
    expected = corrected_account(root, before, req, attribution)
    if expected != after:
        raise ValueError("account correction changed fields beyond confirmed display and snapshot metadata")


def verify_applied(root: Path, event: dict, attribution: dict) -> dict | None:
    result = corrected_objects(root, event, attribution)
    if not result:
        return None
    expected_event, expected_account, req = result
    account = _read(root / "data/state/account_fact.json")
    if event != expected_event or account != expected_account:
        raise ValueError("confirmed display-name correction not published")
    return {"request_id": req["request_id"], "security_code": req["security_code"],
            "canonical_name": req["canonical_name"]}
