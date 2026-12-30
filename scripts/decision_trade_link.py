from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _time(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        # Canonical completion inputs may carry a Beijing timestamp without an
        # explicit offset. Normalize it before PIT comparison; naive/aware
        # comparison must never crash the consistency gate.
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone(timedelta(hours=8)))
        return parsed
    except ValueError:
        return None


def _completion_identity_and_time(path: Path, completion: dict) -> tuple[str, datetime | None]:
    """Read identity/time from complete or legacy completion envelopes."""
    identity = str(completion.get("request_id") or path.name.removesuffix("__scheduled_review_completion.json")).strip()
    stamp = completion.get("requested_at_beijing")
    if not stamp:
        match = re.search(r"(20\d{2}-?\d{2}-?\d{2})[-T](\d{6})", path.name)
        if match:
            raw = match.group(2)
            day = match.group(1).replace("-", "")
            stamp = f"{day[:4]}-{day[4:6]}-{day[6:]}T{raw[:2]}:{raw[2:4]}:{raw[4:]}+08:00"
    return identity, _time(stamp)



def latest_formal_completion(root: Path, through: str = "") -> dict:
    """Latest actual frozen formal completion, not the account's legacy action mirror.

    Identity/time only: this cannot establish a trade or an action. Conflicting
    simultaneous completions stay ambiguous instead of choosing by filename.
    """
    candidates = []
    for path in (root / "requests/live_snapshot").glob("*__scheduled_review_completion.json"):
        item = _load(path)
        if item.get("consumable_by_business_tasks") is False:
            continue
        source = " ".join(str(item.get(k) or "") for k in ("source", "source_type", "environment")).upper()
        if re.search(r"(?:^|[^A-Z0-9])(?:NON_PRODUCTION|SYNTHETIC|FIXTURE|SIMULATION|TEST)(?:$|[^A-Z0-9])", source):
            continue
        if item.get("report_type") != "ETF_FORMAL_DECISION" and not (
            not item.get("report_type") and item.get("task_name") == "ETF正式决策"
        ):
            continue
        content = item.get("final_content") or (item.get("presentation_binding") or {}).get("full_content")
        identity, stamp = _completion_identity_and_time(path, item)
        if not content or not identity or not stamp:
            continue
        if through:
            if stamp.astimezone(timezone(timedelta(hours=8))).date().isoformat() > through[:10]:
                continue
            cutoff = _time(through) if len(through) > 10 else None
            if cutoff and stamp > cutoff:
                continue
        candidates.append((stamp, identity, str(path.relative_to(root))))
    if not candidates:
        return {}
    last_time = max(x[0] for x in candidates)
    latest = [x for x in candidates if x[0] == last_time]
    identities = {x[1] for x in latest}
    if len(identities) != 1:
        return {"status": "AMBIGUOUS", "decision_time": last_time.isoformat()}
    stamp, identity, path = sorted(latest, key=lambda x: x[2])[0]
    return {"status": "FROZEN_COMPLETION", "decision_id": "FORMAL_COMPLETION:" + identity,
            "decision_time": stamp.isoformat(), "source_path": path}

def _decision_mentions_trade(event: dict, trade: dict) -> bool:
    formal = event.get("formal_decision") or {}
    binding = event.get("presentation_binding") or {}
    text = json.dumps(formal, ensure_ascii=False) + " " + str(binding.get("full_content") or event.get("final_content") or "")
    code = str(trade.get("code") or "")
    name = str(trade.get("name") or "")
    if code and code not in text and name and name not in text:
        return False
    side = str(trade.get("side") or "").upper()
    if side in {"SELL", "S", "卖", "卖出"} or "卖" in side:
        return any(k in text for k in ("卖出", "退出", "降低风险", "减持", "释放"))
    if side in {"BUY", "B", "买", "买入"} or "买" in side:
        return any(k in text for k in ("买入", "Trial", "Confirm", "新增"))
    return True


def _effective_time(event: dict) -> datetime | None:
    """Return exact business-effective decision time when available."""
    return _time(event.get("decision_effective_at_beijing") or event.get("issued_at_beijing") or event.get("decision_time_beijing") or event.get("reviewed_at_beijing") or event.get("recorded_at_beijing"))


def _load_attribution_correction(root: Path, trade: dict) -> tuple[str, dict, str]:
    event_id = str(trade.get("event_id") or "").strip()
    request_dir = root / "requests" / "trade_fact_correction"
    matches = []
    for path in sorted(request_dir.glob("*.json")) if request_dir.exists() else []:
        obj = _load(path)
        if str(obj.get("correction_type") or "").upper() == "DECISION_ATTRIBUTION" and str(obj.get("trade_event_id") or "") == event_id and str(obj.get("status") or "").upper() in {"APPLIED", "RECONCILED"}:
            matches.append(obj)
    ids = {str(x.get("linked_decision_id") or "") for x in matches} - {""}
    if not matches:
        # A materialized formal association and immutable request remain durable
        # after the latest-receipt slot is used by a subsequent correction.
        for path in sorted(request_dir.glob("*.json")) if request_dir.exists() else []:
            obj = _load(path)
            identity = str(obj.get("linked_decision_id") or "")
            attr = trade.get("execution_attribution") or {}
            if (obj.get("correction_type") == "DECISION_ATTRIBUTION"
                and obj.get("trade_event_id") == event_id
                and identity
                and identity == trade.get("linked_decision_id")
                and attr.get("status") == "READY" and attr.get("decision_id") == identity):
                matches.append(obj)
        if matches:
            if len(matches) != 1:
                return "", {}, "CORRECTION_CONFLICT"
            return str(matches[0]["linked_decision_id"]), matches[0], "CANONICAL_CORRECTION"
        # Raw correction ingress is immutable and therefore intentionally does
        # not gain a derived status field.  Once the canonical correction owner
        # has applied it, consume the durable receipt as the effective
        # attribution instead of falling back to heuristic decision matching.
        receipt = _load(root / "data" / "state" / "trade_fact_correction_receipt.json")
        receipt_decision_id = str(receipt.get("linked_decision_id") or trade.get("linked_decision_id") or "").strip()
        if (
            str(receipt.get("status") or "").upper() in {"APPLIED", "RECONCILED"}
            and str(receipt.get("trade_event_id") or "") == event_id
            and receipt_decision_id
        ):
            return receipt_decision_id, receipt, "CANONICAL_CORRECTION_RECEIPT"
        return "", {}, "NO_CANONICAL_CORRECTION"
    if len(matches) != 1 or len(ids) != 1: return "", {}, "CORRECTION_CONFLICT"
    return next(iter(ids)), matches[0], "CANONICAL_CORRECTION"



def _completion_candidates(root: Path, trade: dict, trade_time: datetime) -> list[tuple[datetime, str, dict]]:
    """Read existing Formal Decision completions as decision evidence.

    A completion is not a second decision object. It is the already-frozen
    business decision record produced by the task. This fallback is used only
    when no canonical events/decisions object exists, and only for a PIT-valid
    completion that explicitly names the traded code and compatible action.
    """
    completion_dir = root / "requests" / "live_snapshot"
    code = str(trade.get("code") or "").strip()
    name = str(trade.get("name") or "").strip()
    side = str(trade.get("side") or "").upper()
    if not code or not completion_dir.exists():
        return []
    candidates: list[tuple[datetime, str, dict]] = []
    for path in sorted(completion_dir.glob("*__scheduled_review_completion.json")):
        completion = _load(path)
        if (
            str(completion.get("task_name") or completion.get("task_id") or "").strip() != "ETF正式决策"
            or (completion.get("report_type") and str(completion.get("report_type") or "").upper() != "ETF_FORMAL_DECISION")
        ):
            continue
        completion_id, decision_time = _completion_identity_and_time(path, completion)
        if decision_time is None or decision_time > trade_time:
            continue
        content = str(completion.get("final_content") or "")
        if code not in content and (not name or name not in content):
            continue
        if side in {"BUY", "B", "买", "买入"} or "买" in side:
            if not any(token in content for token in ("Trial", "Confirm", "新增部署", "买入")):
                continue
        elif side in {"SELL", "S", "卖", "卖出"} or "卖" in side:
            if not any(token in content for token in ("减持", "退出", "释放", "卖出", "降低风险")):
                continue
        proxy_id = f"FORMAL_COMPLETION:{completion_id}"
        proxy = {
            "event_type": "FORMAL_DECISION_COMPLETION_EVIDENCE",
            "decision_id": proxy_id,
            "request_id": completion_id,
            "parent_request_id": completion.get("parent_request_id"),
            "task_id": completion.get("task_id"),
            "report_type": completion.get("report_type"),
            "decision_effective_at_beijing": decision_time.isoformat(),
            "issued_at_beijing": decision_time.isoformat(),
            "recorded_at_beijing": decision_time.isoformat(),
            "decision_effective_ordering": "BEFORE_EXECUTION",
            "timing_quality": "USER_CONFIRMED_BOUNDED",
            "candidate_code": code,
            "candidate_name": name,
            "formal_decision": {
                "completion_request_id": completion.get("request_id"),
                "final_content": content,
                "source": completion.get("source"),
            },
            "attribution_source": str(path.relative_to(root)).replace("\\", "/"),
        }
        candidates.append((decision_time, proxy_id, proxy))
    return candidates


def completion_action_matches(content: str, trade: dict) -> bool:
    """Read object-local, positive human execution advice, not execution itself.

    "不自动下单" and "实际成交尚未确认/实际部署0" describe the
    pre-execution boundary, not a refusal of an affirmative recommendation.
    Conversely, a name appearing in unrelated discussion or a denied action
    is not a buy/sell decision.
    """
    code = str(trade.get("code") or trade.get("security_code") or "").strip()
    name = str(trade.get("name") or "").strip()
    side = str(trade.get("side") or "").upper()
    if not code or side not in {"BUY","B","买","买入","SELL","S","卖","卖出"}:
        return False
    final = re.search(r"【最终管理动作】\s*(.*?)(?=\n【|\Z)", content, re.S)
    scope = final.group(1) if final else content
    buy = side in {"BUY","B","买","买入"}
    amount=r"[\d,，.]+\s*(?:元|万元)?"
    pattern=(r"(?:建议(?:小额|人工评估|优先|约)?\s*(?:进入|新建|新增|建立|直接)?\s*(?:"+amount+r")?\s*Trial|建议\s*Trial\s*(?:上限)?\s*"+amount+r"|Trial\s*上限\s*[1-9][\d,，.]*\s*(?:元|万元)|新建\s*(?:"+amount+r")?\s*Trial|(?:升级|新建|直接|建立)\s*Confirm|Confirm\s*升级|确认新增\s*"+amount+r"|买入)"
             if buy else r"全部(?:退出|卖出|释放|减持)|(?:建议|止损|止盈|人工)\s*(?:部分)?(?:退出|卖出|降低风险|释放|减持)|退出\s*[\d,，]+份|卖出|降低风险|部分(?:释放|减持)|减持")
    for line in scope.splitlines():
        if code not in line and (not name or name not in line):
            continue
        codes=set(re.findall(r"(?<!\d)\d{6}(?!\d)",line))
        single_object=(codes=={code})
        for clause in re.split(r"[；;。]",line):
            local=(code in clause or (name and name in clause))
            # A same-line unlabeled subclause following the sole named
            # object may contain its capital decision, e.g. 确认新增10,000元.
            if not local and not (single_object and not re.search(r"(?<!\d)\d{6}(?!\d)",clause)):
                continue
            clause=re.split(r"(?:若|如果|只有在|否则|改变条件是)",clause,maxsplit=1)[0]
            if not clause.strip():continue
            if re.search(r"(?:不|未|暂缓|取消|禁止|不得|无需|无须)[^，,；。]{0,8}(?:新建\s*Trial|新增\s*Trial|升级\s*Confirm|新增|买入|卖出|全部退出|减持)",clause,re.I):
                continue
            if re.search(pattern,clause,re.I):
                return True
    return False

def explicit_formal_completion(root: Path, trade: dict, requested_id: str, *, strict: bool = False) -> tuple[str, dict, str]:
    """Resolve only the named frozen completion; never fall back to a different decision."""
    if requested_id.startswith("FORMAL_COMPLETION:"):
        completion_request_id = requested_id.split(":", 1)[1].strip().removesuffix("__scheduled_review_completion")
        requested_id = "FORMAL_COMPLETION:"+completion_request_id
        if not re.fullmatch(r"[A-Za-z0-9_.+-]+", completion_request_id):
            return "", {}, "EXPLICIT_COMPLETION_INVALID"
        completion_path = root / "requests" / "live_snapshot" / f"{completion_request_id}__scheduled_review_completion.json"
        completion = _load(completion_path) if completion_request_id else {}
        completion_id, completion_time = _completion_identity_and_time(completion_path, completion)
        execution_time = _time(trade.get("executed_at_beijing") or trade.get("confirmed_at_beijing"))
        content = str(completion.get("final_content") or "")
        is_formal = (
            str(completion.get("task_name") or completion.get("task_id") or "").strip() == "ETF正式决策"
            and (not completion.get("report_type") or str(completion.get("report_type") or "").upper() == "ETF_FORMAL_DECISION")
        )
        code = str(trade.get("code") or "")
        name = str(trade.get("name") or "")
        mentions_trade = bool(completion and (code in content or (name and name in content)))
        buy_side = str(trade.get("side") or "").upper() in {"BUY", "B", "买", "买入"}
        action_match = any(token in content for token in (("Trial", "Confirm", "新增部署", "买入") if buy_side else ("减持", "退出", "释放", "卖出", "降低风险")))
        if is_formal and requested_id == f"FORMAL_COMPLETION:{completion_id}" and completion_time and execution_time and completion_time < execution_time and mentions_trade and action_match and (not strict or completion_action_matches(content, trade)):
            proxy = {
                "event_type": "FORMAL_DECISION_COMPLETION_EVIDENCE",
                "decision_id": requested_id,
                "request_id": completion_id,
                "report_type": completion.get("report_type"),
                "decision_effective_at_beijing": completion_time.isoformat(),
                "issued_at_beijing": completion_time.isoformat(),
                "recorded_at_beijing": completion_time.isoformat(),
                "decision_effective_ordering": "BEFORE_EXECUTION",
                "timing_quality": "USER_CONFIRMED_BOUNDED",
                "candidate_code": code,
                "candidate_name": name,
                "formal_decision": {"completion_request_id": completion_request_id, "final_content": content, "source": completion.get("source")},
                "attribution_source": str(completion_path.relative_to(root)).replace("\\", "/"),
                "execution_price_references": completion.get("execution_price_references"),
            }
            return requested_id, proxy, "EXPLICIT_FORMAL_COMPLETION_PIT_VALID"
    return "", {}, "EXPLICIT_COMPLETION_INVALID"


def resolve_link(root: Path, trade: dict, requested_id: str = "") -> tuple[str, dict, str]:
    """Return a decision no later than the confirmed trade time.

    Explicit links are kept only when PIT-valid. Otherwise choose the latest prior
    formal decision that actually mentions the traded object and compatible action.
    Never link a trade to a later confirmation event.
    """
    trade_time = _time(trade.get("executed_at_beijing") or trade.get("executed_at") or trade.get("confirmed_at_beijing"))
    decision_dir = root / "events" / "decisions"
    if trade_time is None or not decision_dir.exists():
        return "", {}, "NO_VALID_TRADE_TIME"

    corrected_id, _correction, correction_status = _load_attribution_correction(root, trade)
    if correction_status == "CORRECTION_CONFLICT":
        return "", {}, correction_status
    if corrected_id:
        if corrected_id.startswith("FORMAL_COMPLETION:"):
            identity, decision, _ = explicit_formal_completion(root, trade, corrected_id, strict=True)
            return (identity, decision, correction_status) if identity else ("", {}, "CORRECTION_PIT_INVALID")
        decision = _load(decision_dir / f"{corrected_id}.json")
        if not decision:
            # Canonical scheduled Formal Decisions are owned by the review
            # event store.  Attribution corrections may therefore point to a
            # reviewed decision rather than an older events/decisions file.
            for candidate in sorted((root / "events" / "reviews").glob("formal_*.json")):
                obj = _load(candidate)
                if str(obj.get("decision_id") or "") == corrected_id:
                    decision = obj
                    break
        dt = _effective_time(decision)
        tt = _time(trade.get("confirmed_at_beijing") or trade.get("executed_at_beijing"))
        if not decision or not dt or not tt or dt >= tt:
            return "", {}, "CORRECTION_PIT_INVALID"
        if not _decision_mentions_trade(decision, trade):
            return "", {}, "CORRECTION_ACTION_MISMATCH"
        return corrected_id, decision, correction_status
    requested_id = str(requested_id or trade.get("linked_decision_id") or "")
    try:
        from historical_case_closure import audited_item
    except ModuleNotFoundError:
        from scripts.historical_case_closure import audited_item
    disposition = audited_item(root,trade)
    if disposition:
        requested_id = str(disposition.get("effective_decision_id") or "")
        if not requested_id:
            return "", {}, "HISTORICAL_CASE_AUDITED_NON_FORMAL"
    audited = bool(disposition) or (trade.get("execution_attribution") or {}).get("resolution","").startswith("HISTORICAL_CASE_AUDITED")
    executed = _time(trade.get("executed_at_beijing") or trade.get("executed_at") or trade.get("confirmed_at_beijing"))
    strict_current = bool(executed and executed.date().isoformat() > "2026-12-25")
    if not requested_id and ((trade.get("execution_attribution") or {}).get("status")=="NO_LINKED_DECISION" or strict_current):
        return "", {}, "NO_PRIOR_MATCHING_DECISION"
    if requested_id.startswith("FORMAL_COMPLETION:"):
        explicit = explicit_formal_completion(root, trade, requested_id,strict=bool(audited or strict_current))
        if explicit[0]:
            return explicit
        if audited or strict_current:
            return "", {}, "NO_PRIOR_MATCHING_DECISION"
    if requested_id:
        path = decision_dir / f"{requested_id}.json"
        event = _load(path) if path.exists() else {}
        decision_time = _effective_time(event)
        recorded_time = _time(event.get("recorded_at_beijing"))
        if event and _decision_mentions_trade(event, trade):
            if decision_time and decision_time <= trade_time:
                return requested_id, event, "EXPLICIT_PIT_VALID"
            if (
                recorded_time and recorded_time >= trade_time
                and str(event.get("decision_effective_ordering") or "").upper() == "BEFORE_EXECUTION"
                and str(event.get("timing_quality") or "").upper() in {"USER_CONFIRMED_BOUNDED", "USER_CONFIRMED"}
            ):
                return requested_id, event, "EXPLICIT_ASYNC_CANONICALIZATION"

    if audited or strict_current:
        return "", {}, "NO_PRIOR_MATCHING_DECISION"
    candidates: list[tuple[datetime, str, dict]] = []
    for path in decision_dir.glob("*.json"):
        event = _load(path)
        decision_time = _effective_time(event)
        if decision_time is None or decision_time > trade_time:
            continue
        if not _decision_mentions_trade(event, trade):
            continue
        candidates.append((decision_time, str(event.get("decision_id") or path.stem), event))
    if candidates:
        _, decision_id, event = max(candidates, key=lambda x: x[0])
        return decision_id, event, "AUTO_PRIOR_MATCH"

    completion_candidates = _completion_candidates(root, trade, trade_time)
    if completion_candidates:
        _, decision_id, event = max(completion_candidates, key=lambda x: x[0])
        return decision_id, event, "CANONICAL_COMPLETION_PIT_MATCH"
    return "", {}, "NO_PRIOR_MATCHING_DECISION"


def _verified_execution_price(event: dict, trade: dict, root: Path) -> float | None:
    """Only explicit, hash-bound action rows can supply a new benchmark."""
    refs = event.get("execution_price_references")
    side = {"B": "BUY", "S": "SELL", "买": "BUY", "买入": "BUY", "卖": "SELL", "卖出": "SELL"}.get(
        str(trade.get("side") or "").upper(), str(trade.get("side") or "").upper()
    )
    code = str(trade.get("code") or "")
    if not isinstance(refs, list) or side not in {"BUY", "SELL"} or not re.fullmatch(r"\d{6}", code):
        return None
    matches = [x for x in refs if isinstance(x, dict) and x.get("code") == code and x.get("side") == side]
    if len(matches) != 1:
        return None
    ref = matches[0]
    rel = str(ref.get("snapshot_path") or "")
    checksum = str(ref.get("snapshot_sha256") or "")
    if not re.fullmatch(r"data/market/snapshots/20\d{2}-\d{2}-\d{2}_\d{6}\.json", rel) or not re.fullmatch(r"[0-9a-f]{64}", checksum):
        return None
    try:
        raw = (root / rel).read_bytes()
        if hashlib.sha256(raw).hexdigest() != checksum:
            return None
        payload = json.loads(raw)
    except (OSError, ValueError):
        return None
    if (not isinstance(payload, dict) or payload.get("quality_status") != "PASS"
        or payload.get("market_phase") not in {"CONTINUOUS_MORNING", "CONTINUOUS_AFTERNOON"}):
        return None
    policy = _load(root / "config/market/runtime_policy.json")
    limit = policy.get("fresh_max_age_seconds", 900) if isinstance(policy, dict) else 900
    if not isinstance(limit, int) or not 0 < limit <= 900:
        return None
    cutoff = _effective_time(event)
    captured = _time(payload.get("captured_at_beijing") or payload.get("captured_at"))
    if not cutoff or not captured or captured > cutoff:
        return None
    if payload.get("market_date") != cutoff.astimezone(timezone(timedelta(hours=8))).date().isoformat():
        return None
    rows = payload.get("rows")
    if not isinstance(rows, list):
        return None
    rows = [x for x in rows if isinstance(x, dict) and x.get("symbol") == code]
    if len(rows) != 1 or rows[0].get("quality_status") != "PASS" or rows[0].get("tradable") is False:
        return None
    quote_at = _time(rows[0].get("as_of_beijing"))
    if (not quote_at or quote_at > captured
        or (cutoff - quote_at).total_seconds() > limit
        or quote_at != _time(ref.get("quote_as_of_beijing"))):
        return None
    try:
        price, claimed = float(rows[0]["close"]), float(ref["price"])
        if math.isfinite(price) and price > 0 and price == claimed:
            return price
    except (KeyError, TypeError, ValueError):
        pass
    return None


def decision_price_for_trade(event: dict, trade: dict, root: Path | None = None):
    """Return only an action-object price, never a comparison candidate price."""
    if event.get("execution_price_references") is not None:
        return _verified_execution_price(event, trade, root) if root is not None else None
    code = str(trade.get("code") or "")
    if str(event.get("candidate_code") or "") == code:
        price = event.get("price_at_decision")
        try:
            if price is not None:
                return float(price)
        except (TypeError, ValueError):
            pass

    # A multi-action decision may carry an explicit per-action price.  The
    # comparison snapshot is evidence for candidate selection, not a traded
    # object's decision price and must never be used for slippage attribution.
    formal = event.get("formal_decision") or {}
    actions = formal.get("actions") or formal.get("action_objects") or []
    if isinstance(actions, dict):
        actions = list(actions.values())
    for action in actions if isinstance(actions, list) else []:
        if not isinstance(action, dict):
            continue
        action_code = str(action.get("code") or action.get("security_code") or "").strip()
        if action_code != code:
            continue
        price = action.get("decision_price") or action.get("price_at_decision") or action.get("price")
        try:
            if price is not None:
                return float(price)
        except (TypeError, ValueError):
            pass
    return None
