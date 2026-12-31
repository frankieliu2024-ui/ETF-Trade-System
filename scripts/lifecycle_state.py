"""Canonical, read-only projection of executed Trial lifecycles.

Lifecycle state is derived from formal decision and execution facts.  It is
not a second event store and it never creates a permission, order, or trade.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")


def _completion_identity_and_time(path: Path, completion: dict[str, Any]) -> tuple[str, datetime | None]:
    """Support complete and legacy completion envelopes uniformly."""
    identity = str(completion.get("request_id") or path.name.removesuffix("__scheduled_review_completion.json")).strip()
    stamp = completion.get("requested_at_beijing")
    if not stamp:
        match = re.search(r"(20\d{2}-?\d{2}-?\d{2})[-T](\d{6})", path.name)
        if match:
            raw = match.group(2)
            day = match.group(1).replace("-", "")
            stamp = f"{day[:4]}-{day[4:6]}-{day[6:]}T{raw[:2]}:{raw[2:4]}:{raw[4:]}+08:00"
    return identity, parse_time(stamp)


def _load(path: Path, fallback: Any) -> Any:
    if not path.exists():
        return fallback
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return fallback


def parse_time(value: object) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI)
    return dt.astimezone(SHANGHAI)


def _is_trading_day(day: date, calendar: dict[str, Any]) -> bool:
    return day.weekday() < 5 and day.isoformat() not in set(calendar.get("closed_dates") or [])


def add_trading_days(start: date, count: int, calendar: dict[str, Any]) -> date:
    """Return the count-th A-share trading day after start (T+0 is start)."""
    if count <= 0:
        return start
    day, remaining = start, count
    while remaining:
        day += timedelta(days=1)
        if _is_trading_day(day, calendar):
            remaining -= 1
    return day


def trading_day_offset(start: date, end: date, calendar: dict[str, Any]) -> int | None:
    if end < start or not _is_trading_day(start, calendar):
        return None
    offset, day = 0, start
    while day < end:
        day += timedelta(days=1)
        if _is_trading_day(day, calendar):
            offset += 1
    return offset




_NON_PRODUCTION_MARKERS = ("TEST", "FIXTURE", "SYNTHETIC", "SIMULATION", "REPLAY")


def _is_production_fact(event: dict[str, Any]) -> bool:
    """Reject explicitly non-production evidence from formal/lifecycle projections."""
    if event.get("consumable_by_business_tasks") is False:
        return False
    if str(event.get("environment") or "").upper() in {"NON_PRODUCTION", "TEST"}:
        return False
    source = " ".join(str(event.get(key) or "") for key in ("source", "source_type", "record_type", "event_id")).upper()
    return not any(marker in source for marker in _NON_PRODUCTION_MARKERS)


def _formal_decisions(root: Path) -> list[dict[str, Any]]:
    result = []
    directories = [root / "events" / "decisions", root / "events" / "reviews"]
    paths = []
    for directory in directories:
        if directory.exists():
            paths.extend(sorted(directory.glob("*.json")))
    for path in paths:
        event = _load(path, {})
        if not _is_production_fact(event):
            continue
        formal = event.get("formal_decision") or {}
        if not isinstance(formal, dict):
            formal = {}
        event_type = str(event.get("event_type") or "").upper()
        if event_type == "FORMAL_DECISION_REPORT" and not formal:
            binding = event.get("presentation_binding") or {}
            content = str(binding.get("full_content") or event.get("final_content") or "")
            code_match = re.search(r"(?:候选|机会ETF)[^\n]*?(\d{6})", content)
            trial_match = re.search(r"(\d{6})[^\n。；]*?(?:进入Trial|Trial评估|Trial上限)", content)
            code = (trial_match or code_match).group(1) if (trial_match or code_match) else ""
            if code and re.search(rf"{code}[^\n。；]*?(?:进入Trial|Trial评估|Trial上限)", content):
                event = dict(event)
                event["formal_decision"] = {
                    "lifecycle": "允许Trial",
                    "candidate_code": code,
                    "candidate_name": "",
                    "main_candidate": content,
                }
                formal = event["formal_decision"]
        lifecycle = str(formal.get("lifecycle") or event.get("lifecycle") or "")
        risk_permission = str(formal.get("risk_permission") or event.get("risk_permission") or "")
        # Some canonical Formal Decision events recorded the Trial grant in
        # risk_permission while leaving lifecycle/hypothesis_id unresolved.
        # The linked executed BUY remains the required second fact; this
        # recovery must never infer a lifecycle from holdings or a symbol alone.
        trial_granted = "Trial" in lifecycle or "允许Trial" in risk_permission
        if not trial_granted:
            continue
        # A few historical events carry a permissive risk_permission while the
        # candidate-specific decision is only observation/exit.  Do not let
        # that stale field manufacture a Trial, especially when the same
        # hypothesis belongs to a later, genuinely executed BUY.
        candidate_code = str(event.get("candidate_code") or formal.get("candidate_code") or "").strip()
        candidate_name = str(event.get("candidate_name") or formal.get("candidate_name") or "").strip()
        candidate_text = " ".join(
            str(formal.get(key) or event.get(key) or "")
            for key in ("lifecycle", "main_candidate", "amount_action", "decisive_reason")
        )
        identity_present = bool(
            (candidate_code and candidate_code in candidate_text)
            or (candidate_name and candidate_name in candidate_text)
        )
        main_candidate_text = str(formal.get("main_candidate") or event.get("main_candidate") or "")
        amount_text = str(formal.get("amount_action") or event.get("amount_action") or "")
        candidate_trial = any(token in main_candidate_text for token in (
            "Trial机会成立", "Trial评估成立", "进入Trial并", "试探性部署成立",
            "已执行Trial", "Trial已执行", "Trial评估",
        ))
        candidate_observation_only = (
            any(token in main_candidate_text for token in ("观察", "观察机会"))
            and not candidate_trial
            and candidate_code not in amount_text
            and candidate_name not in amount_text
        )
        if identity_present and candidate_observation_only:
            continue
        if not event.get("hypothesis_id") and not ("允许Trial" in risk_permission and event.get("candidate_code")) and not (event_type == "FORMAL_DECISION_REPORT" and candidate_trial and candidate_code):
            continue
        result.append(event)
    return result


def _trial_statement(content: str, code: str) -> bool:
    """Require a positive, object-local Trial statement, not a nearby keyword."""
    for clause in re.split(r"[。；;\n]", content.replace("\\n", "\n")):
        codes = set(re.findall(r"(?<!\d)\d{6}(?!\d)", clause))
        if codes != {code} or re.search(r"不(?:建议|进入|新建|建立|通过|允许)|未(?:达到|通过)|若|如果|取消|暂缓|否决", clause):
            continue
        if re.search(r"Trial评估成立|达到Trial评估标准|建议Trial|新建Trial|Trial金额|Trial通过审查|优先Trial|进入Trial并", clause):
            return True
    return False


def _completion_trial_decisions(root: Path, executions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Canonical linked execution owns its Trial; legacy recovery is unique only."""
    result = []
    completion_dir = root / "requests" / "live_snapshot"
    completions = {}
    for path in sorted(completion_dir.glob("*__scheduled_review_completion.json")):
        completion = _load(path, {})
        if not _is_production_fact(completion):
            continue
        if completion.get("report_type") != "ETF_FORMAL_DECISION" and not (
            not completion.get("report_type") and str(completion.get("task_name") or completion.get("task_id") or "") == "ETF正式决策"
        ):
            continue
        identity, when = _completion_identity_and_time(path, completion)
        binding = completion.get("presentation_binding") or {}
        content = str(completion.get("final_content") or binding.get("full_content") or "")
        if identity and when and content:
            completions.setdefault(f"FORMAL_COMPLETION:{identity}", []).append((when, content, completion))
    for execution in executions:
        if str(execution.get("side") or "").upper() != "BUY":
            continue
        linked = str(execution.get("linked_decision_id") or "").strip()
        code = str(execution.get("code") or "").strip()
        if not code:
            continue
        if linked:
            # Never override a supplied canonical link with a different report;
            # a broker-confirmed Trial role is independent of prose spelling.
            matches = [(linked, when, completion, content) for when, content, completion in completions.get(linked, [])
                       if str(execution.get("lifecycle") or "") == "Trial" or _trial_statement(content, code)]
        else:
            when = parse_time(execution.get("executed_at_beijing") or execution.get("execution_date"))
            # No receipt-time matching. Only an independently identified
            # same-day opening with one positive object-specific statement.
            matches = [(identity, t, completion, content) for identity, entries in completions.items()
                       for t, content, completion in entries if when and t.date() == when.date()
                       and t <= when and _trial_statement(content, code)]
        if len(matches) != 1:
            continue
        identity, when, completion, content = matches[0]
        # Only explicit, object-local, frozen hypothesis evidence can attach a
        # hypothesis to this exact linked opening. Never reconstruct old text.
        summary = completion.get("fact_summary") or {}
        objects = summary.get("research_decision_objects") or [] if isinstance(summary, dict) else []
        explicit = []
        for obj in objects:
            if not isinstance(obj, dict):
                continue
            primary = str(obj.get("code") or "").strip()
            alternate = str(obj.get("security_code") or "").strip()
            if (primary and alternate and primary != alternate) or (primary or alternate) != code or obj.get("action_class") != "BUY":
                continue
            quote = str(obj.get("source_text") or "")
            hypothesis = str(obj.get("hypothesis") or "").strip()
            invalidation = str(obj.get("invalidation_condition") or "").strip()
            codes = set(re.findall(r"(?<!\d)\d{6}(?!\d)", quote))
            if quote and quote in content and codes == {code} and hypothesis and invalidation and hypothesis in quote and invalidation in quote:
                explicit.append((hypothesis, invalidation))
        hypothesis_id = None
        if len(set(explicit)) == 1:
            import hashlib
            # This identifies the documented hypothesis; it does not invent
            # a hypothesis or replace the original decision/trade identity.
            hypothesis_id = "HYP_" + hashlib.sha256((identity + "|" + code + "|" + explicit[0][0] + "|" + explicit[0][1]).encode()).hexdigest()[:24]
        result.append({
            "decision_id": identity, "candidate_code": code,
            "candidate_name": execution.get("name"), "hypothesis_id": hypothesis_id,
            "hypothesis_evidence": {"hypothesis": explicit[0][0], "invalidation_condition": explicit[0][1]} if hypothesis_id else None,
            "decision_time_beijing": when.isoformat(),
            "_linked_execution_id": execution.get("event_id"), "_completion_trial": True,
        })
    return result


def _state_sync_trial_decisions(root: Path, executions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Recover an explicitly recorded Trial from the canonical state-sync ingress.

    This is a read-only recovery for broker-confirmed executions whose formal
    decision record predates the state-sync ingress or is no longer resolvable.
    It accepts only an exact ``Trial`` marker on an executed broker-screenshot
    trade with a non-empty decision attribution.  It never infers a lifecycle
    from holdings, a symbol, or a current Dashboard row, and it never grants
    trading authority.
    """
    result = []
    for execution in executions:
        if str(execution.get("side") or "").upper() != "BUY":
            continue
        if str(execution.get("lifecycle") or "").strip() != "Trial":
            continue
        if str(execution.get("source") or "").strip() != "CHATGPT_USER_BROKER_SCREENSHOT":
            continue
        decision_id = str(execution.get("linked_decision_id") or "").strip()
        code = str(execution.get("code") or "").strip()
        event_id = str(execution.get("event_id") or "").strip()
        if not decision_id or not code or not event_id:
            continue
        result.append({
            "decision_id": decision_id,
            "candidate_code": code,
            "candidate_name": execution.get("name"),
            "hypothesis_id": execution.get("hypothesis_id"),
            "decision_time_beijing": execution.get("executed_at_beijing") or execution.get("confirmed_at_beijing"),
            "_linked_execution_id": event_id,
            "_state_sync_trial": True,
        })
    return result


def _executions(root: Path) -> list[dict[str, Any]]:
    result = []
    directory = root / "events" / "trades"
    for path in sorted(directory.glob("*.json")) if directory.exists() else []:
        event = _load(path, {})
        if not _is_production_fact(event):
            continue
        if str(event.get("execution_status") or "").upper() == "EXECUTED":
            # Attribution corrections are projection inputs, not mutations of
            # the immutable broker trade fact.  Lifecycle must consume the
            # same canonical attribution resolver as execution-quality and
            # consistency checks; otherwise a repaired trade remains invisible
            # to the Trial projection.
            projected = dict(event)
            try:
                from decision_trade_link import resolve_link
            except ModuleNotFoundError:
                from scripts.decision_trade_link import resolve_link
            resolved, _decision, _status = resolve_link(root, projected, str(projected.get("linked_decision_id") or ""))
            if resolved:
                projected["linked_decision_id"] = resolved
                if (projected.get("lifecycle") == "Confirm"
                        and _status == "EXPLICIT_FORMAL_COMPLETION_PIT_VALID"):
                    content = _decision["formal_decision"]["final_content"]
                    code = str(projected.get("code") or "")
                    projected["_confirm_upgrade"] = any(
                        code in clause
                        and re.search(r"(?:完成|执行|形成|立即)[^。\n]{0,20}Confirm升级|建议Confirm升级", clause)
                        and not re.search(r"不|未|暂缓|取消|若|如果|禁止", clause)
                        for clause in re.split(r"[。；;\n]", content)
                    )
            result.append(projected)

    # Account maintenance canonicalizes confirmed trades in account_fact.json.
    # Use those facts as a read-only fallback when the immutable trade event is
    # absent, so lifecycle projection remains continuous.
    known_ids = {str(item.get("event_id") or "") for item in result}
    account = _load(root / "data" / "state" / "account_fact.json", {})
    trade_facts = account.get("confirmed_trades") or []
    rich_trades = {str(item.get("event_id") or ""): item for item in (account.get("trades") or []) if isinstance(item, dict) and item.get("event_id")}
    decisions = _formal_decisions(root)
    for fact in trade_facts:
        if not isinstance(fact, dict):
            continue
        event_id = str(fact.get("event_id") or "").strip()
        if not event_id or event_id in known_ids:
            continue
        rich = rich_trades.get(event_id, {})
        code = str(fact.get("code") or rich.get("code") or "").strip()
        if not code:
            continue
        linked_text = str(fact.get("linked_formal_decision") or rich.get("decision_reference") or "").strip()
        linked_id = ""
        for decision in decisions:
            content = str(decision.get("final_content") or (decision.get("formal_decision") or {}).get("final_content") or "")
            if linked_text and linked_text in content:
                linked_id = str(decision.get("decision_id") or "")
                break
        lifecycle = str(rich.get("lifecycle") or ("Confirm" if "Confirm" in str(rich.get("role") or "") else "Trial"))
        result.append({
            "event_id": event_id, "idempotency_key": event_id, "event_type": "BROKER_TRADE",
            "execution_status": "EXECUTED", "source": fact.get("source") or rich.get("source") or "CHATGPT_USER_BROKER_SCREENSHOT",
            "code": code, "name": fact.get("name") or rich.get("name") or code,
            "side": str(fact.get("side") or rich.get("side") or "").upper(),
            "quantity": fact.get("quantity") or rich.get("quantity"), "price": fact.get("price") or rich.get("price"),
            "amount": fact.get("gross_amount") or rich.get("amount"),
            "executed_at_beijing": fact.get("trade_time_beijing") or rich.get("executed_at_beijing"),
            "confirmed_at_beijing": fact.get("trade_time_beijing") or rich.get("confirmed_at_beijing"),
            "execution_date": str(fact.get("trade_time_beijing") or rich.get("executed_at_beijing") or "")[:10],
            "lifecycle": lifecycle, "linked_decision_id": linked_id,
        })
        known_ids.add(event_id)
    return result


def _resolution(
    root: Path,
    trial: dict[str, Any],
    as_of: date,
    executions: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Resolve a Trial from a later decision or uniquely attributable exit.

    Historical/overdue Trials may be covered by the latest formal decision for
    the same security even when the old event lacks a hypothesis link.  This
    is a decision-coverage projection only; it never attributes a trade or
    closes a specific lot.
    """
    hypothesis = str(trial.get("hypothesis_id") or "")
    formal = trial.get("formal_decision") or {}
    if not isinstance(formal, dict):
        formal = {}
    code = str(
        trial.get("candidate_code")
        or formal.get("candidate_code")
        or ""
    ).strip()
    decision_time = parse_time(trial.get("decision_time_beijing"))
    candidates = []
    directory = root / "events" / "decisions"
    for path in sorted(directory.glob("*.json")) if directory.exists() else []:
        event = _load(path, {})
        if (not hypothesis or event.get("decision_id") == trial.get("decision_id")
                or str(event.get("hypothesis_id") or "") != hypothesis):
            continue
        # When the opening Trial has no hypothesis link, do not let an
        # unrelated Formal Decision resolve it merely because that decision
        # contains another symbol's Confirm/exit keyword.
        event_text = json.dumps(event, ensure_ascii=False)
        if code and code not in event_text and (not str(trial.get("candidate_name") or "").strip() or str(trial.get("candidate_name") or "").strip() not in event_text):
            continue
        event_time = parse_time(event.get("decision_time_beijing"))
        if not event_time or event_time.date() > as_of or (decision_time and event_time < decision_time):
            continue
        formal = event.get("formal_decision") or {}
        lifecycle = str(formal.get("lifecycle") or "")
        if event.get("hypothesis_closed") or str(formal.get("hypothesis_status") or "").upper() == "CLOSED":
            status = "FAILED_EXIT_EVALUATION" if ("退出" in lifecycle or "失败" in lifecycle) else "RESOLVED"
        elif "Confirm" in lifecycle and not re.search(r"不(?:升级|进入|建议|允许)Confirm|未(?:升级|达到|通过)|暂缓|若|如果", lifecycle):
            status = "CONFIRM_EVALUATION"
        else:
            continue
        candidates.append((event_time or datetime.min.replace(tzinfo=SHANGHAI), status, event))
    if candidates:
        _, status, event = max(candidates, key=lambda x: x[0])
        return {"status": status, "decision_id": event.get("decision_id"), "decision_time_beijing": event.get("decision_time_beijing", "")}

    # Legacy/overdue Trial fallback: consume the latest explicit business
    # judgment for this security after the mandatory node.  A mere holding
    # list or code occurrence is insufficient; the decision text must contain
    # the security identity and an action-bearing lifecycle statement.
    mandatory = trial.get("mandatory_decision_market_date")
    if mandatory:
        try:
            mandatory_date = date.fromisoformat(str(mandatory))
        except ValueError:
            mandatory_date = None
    else:
        mandatory_date = None
    if mandatory_date and as_of >= mandatory_date:
        explicit = []
        name = str(trial.get("candidate_name") or "").strip()
        completion_dir = root / "requests" / "live_snapshot"
        source_paths = []
        if directory.exists():
            source_paths.extend(sorted(directory.glob("*.json")))
        if completion_dir.exists():
            source_paths.extend(sorted(completion_dir.glob("*__scheduled_review_completion.json")))
        for path in source_paths:
            event = _load(path, {})
            # Scheduled Review completions may intentionally omit runtime
            # timestamps.  Use the same canonical filename fallback as the
            # completion projection; otherwise a valid later formal decision
            # is invisible to lifecycle resolution and the Trial remains
            # incorrectly overdue.
            if path.parent == completion_dir:
                _, event_time = _completion_identity_and_time(path, event)
            else:
                event_time = parse_time(event.get("decision_time_beijing") or event.get("requested_at_beijing"))
            if not event_time or event_time.date() < mandatory_date:
                continue
            if event.get("decision_id") == trial.get("decision_id"):
                continue
            if path.parent == completion_dir and str(event.get("report_type") or "") != "ETF_FORMAL_DECISION":
                continue
            formal = event.get("formal_decision") or {}
            binding = event.get("presentation_binding") or {}
            if not isinstance(binding, dict):
                binding = {}
            text = " ".join(str(event.get(key) or "") for key in (
                "candidate_code", "candidate_name", "lifecycle", "main_candidate",
                "amount_action", "decisive_reason", "final_content",
            )) + " " + " ".join(str(formal.get(key) or "") for key in (
                "candidate_code", "candidate_name", "lifecycle", "main_candidate",
                "amount_action", "decisive_reason",
            )) + " " + str(binding.get("full_content") or "")
            if code not in text and (not name or name not in text):
                continue
            # A completion can mention several holdings with different
            # lifecycle outcomes.  Classify from the subject's own line first;
            # using the whole report lets another symbol's Confirm keyword
            # incorrectly resolve every overdue Trial as CONFIRM_EVALUATION.
            body = str(event.get("final_content") or binding.get("full_content") or "")
            # A resolution is a terminal Trial judgment, not any ordinary
            # holding review. Segment mixed groups and conditional clauses.
            status = None
            for clause in re.split(r"[。；;\n]", body):
                if not ((code and code in clause) or (name and name in clause)):
                    continue
                if re.search(r"若|如果|一旦|倘若|则|条件|尚未|未到期|不判定", clause):
                    continue
                if re.search(r"失败(?:并|后)?转入?持仓管理", clause):
                    # Do not associate another group's terminal action with
                    # an explicitly continuing object on the same line.
                    before = re.split(r"失败(?:并|后)?转入?持仓管理", clause, maxsplit=1)[0]
                    groups = re.split(r"继续但不追加[，,、：: ]*|继续验证[，,、：: ]*|未到期Trial[：: ]*", before)
                    group = groups[-1]
                    if not ((code and code in group) or (name and name in group)):
                        continue
                    status = "HOLDING_MANAGEMENT"
                    break
                if "Trial" in clause and re.search(r"判定(?:为)?失败|Trial失败", clause) and re.search(r"全部退出|退出评估", clause):
                    status = "FAILED_EXIT_EVALUATION"
                    break
            if not status and not body and str(event.get("candidate_code") or formal.get("candidate_code") or "") == code:
                structured = str(formal.get("lifecycle") or event.get("lifecycle") or "")
                if not re.search(r"若|如果|则|尚未|不升级|未通过", structured):
                    if "持有管理" in structured or "转入持仓管理" in structured:
                        status = "HOLDING_MANAGEMENT"
                    elif "Confirm" in structured:
                        status = "CONFIRM_EVALUATION"
                    elif "Trial失败" in structured and "退出" in structured:
                        status = "FAILED_EXIT_EVALUATION"
            if status and event_time.date() <= as_of:
                identity = (f"FORMAL_COMPLETION:{_completion_identity_and_time(path, event)[0]}"
                            if path.parent == completion_dir else event.get("decision_id"))
                if identity:
                    explicit.append((event_time, status, identity))
        if explicit:
            # First actual terminal commitment retains provenance. Later
            # reviews cannot reopen or disguise it.
            when, status, identity = min(explicit, key=lambda x: x[0])
            return {
                "status": status,
                "resolution_reason": "LATEST_FORMAL_DECISION_COVERAGE",
                "decision_id": identity,
                "decision_time_beijing": when.isoformat(),
            }

    # The lifecycle projection already loaded the canonical execution facts
    # once. Reusing that immutable-in-this-run list avoids rescanning every
    # trade event for each Trial, while preserving the same resolution rules.
    executions = executions if executions is not None else _executions(root)
    buys = [
        x for x in executions
        if str(x.get("code") or "").strip() == code
        and str(x.get("side") or x.get("action") or "").upper() == "BUY"
        and (
            str(x.get("linked_decision_id") or "") == str(trial.get("decision_id") or "")
            or (bool(hypothesis) and str(x.get("hypothesis_id") or "") == hypothesis)
        )
    ]
    sells = [x for x in executions if str(x.get("code") or "").strip() == code and str(x.get("side") or x.get("action") or "").upper() == "SELL"]
    start = parse_time(trial.get("decision_time_beijing")) or datetime.min.replace(tzinfo=SHANGHAI)
    eligible = [x for x in sells if (parse_time(x.get("confirmed_at_beijing") or x.get("executed_at_beijing") or x.get("execution_date")) or datetime.min.replace(tzinfo=SHANGHAI)) >= start]
    # The canonical decision may be recorded after an already-linked, user-confirmed
    # execution.  Attribution identity, not recording time, owns the opening lot.
    buy_qty = sum(float(x.get("quantity") or 0) for x in buys)
    # A same-symbol re-entry creates a new lifecycle, but it must not prevent
    # the prior lifecycle from closing. If the old opening lot is unique and
    # the complete sale occurred before the next same-symbol BUY, that sale is
    # unambiguously attributable to the old lot even when the broker event
    # carries a later decision id. Sales after the next BUY remain fail-closed
    # unless explicitly linked, because they may belong to the new lot.
    opening_times = [
        parse_time(x.get("confirmed_at_beijing") or x.get("executed_at_beijing") or x.get("execution_date"))
        for x in buys
    ]
    opening_time = min((x for x in opening_times if x is not None), default=None)
    later_buys = [
        x for x in executions
        if str(x.get("code") or "").strip() == code
        and str(x.get("side") or x.get("action") or "").upper() == "BUY"
        and x not in buys
        and (
            (parse_time(x.get("confirmed_at_beijing") or x.get("executed_at_beijing") or x.get("execution_date")) or
             datetime.min.replace(tzinfo=SHANGHAI))
            > (opening_time or datetime.min.replace(tzinfo=SHANGHAI))
        )
    ]
    next_buy_time = min(
        (
            parse_time(x.get("confirmed_at_beijing") or x.get("executed_at_beijing") or x.get("execution_date"))
            for x in later_buys
            if parse_time(x.get("confirmed_at_beijing") or x.get("executed_at_beijing") or x.get("execution_date")) is not None
        ),
        default=None,
    )
    explicit_sells = [
        x for x in eligible
        if str(x.get("linked_decision_id") or "") == str(trial.get("decision_id") or "")
        or (bool(hypothesis) and str(x.get("hypothesis_id") or "") == hypothesis)
    ]
    lot_bounded_sells = [
        x for x in eligible
        if next_buy_time is None or
        (parse_time(x.get("confirmed_at_beijing") or x.get("executed_at_beijing") or x.get("execution_date")) or
         datetime.min.replace(tzinfo=SHANGHAI)) < next_buy_time
    ]
    # Explicit links remain authoritative. Otherwise, use the lot boundary only
    # for one uniquely identifiable opening BUY; this closes historical lots
    # before a re-entry without merging them with the new lifecycle.
    # An explicit link is stronger than symbol-level lot inference. Only
    # fall back to the lot boundary when no sell is explicitly attributed.
    attributable_sells = explicit_sells or (
        lot_bounded_sells if len(buys) == 1 else []
    )
    sell_qty = sum(float(x.get("quantity") or 0) for x in attributable_sells)
    if code and attributable_sells and buy_qty > 0 and sell_qty >= buy_qty:
        return {"status": "RESOLVED", "resolution_reason": "CONFIRMED_COMPLETE_SELL", "resolution_event_ids": [x.get("event_id") for x in attributable_sells], "resolution_time_beijing": max((x.get("confirmed_at_beijing") or x.get("executed_at_beijing") or x.get("execution_date") or "") for x in attributable_sells)}
    return None

def _completion_explicit_exit(root: Path, trial: dict[str, Any], executions: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Resolve only a uniquely linked, fully sold completion Trial lot.

    Same-symbol sales or later unlinked decisions cannot close this Trial.
    """
    decision_id = str(trial.get("decision_id") or "")
    code = str(trial.get("candidate_code") or "")
    opening_id = str(trial.get("_linked_execution_id") or "")
    buys = [x for x in executions if str(x.get("linked_decision_id") or "") == decision_id
            and str(x.get("code") or "") == code
            and str(x.get("side") or "").upper() == "BUY"]
    if len(buys) != 1 or str(buys[0].get("event_id") or "") != opening_id:
        return None  # Multiple lots cannot be allocated safely by completion identity alone.
    quantity = float(buys[0].get("quantity") or 0)
    if quantity <= 0:
        return None
    sells = [x for x in executions if str(x.get("linked_decision_id") or "") == decision_id
             and str(x.get("code") or "") == code
             and str(x.get("side") or "").upper() == "SELL"]
    opening_time = parse_time(buys[0].get("confirmed_at_beijing") or buys[0].get("executed_at_beijing") or buys[0].get("execution_date"))
    if opening_time is None or any(
        (parse_time(x.get("confirmed_at_beijing") or x.get("executed_at_beijing") or x.get("execution_date")) or
         datetime.min.replace(tzinfo=SHANGHAI)) < opening_time for x in sells
    ):
        return None
    sold = sum(float(x.get("quantity") or 0) for x in sells)
    if not sells or sold < quantity:
        return None
    return {"status": "RESOLVED", "resolution_reason": "EXPLICIT_COMPLETION_LINKED_COMPLETE_SELL",
            "resolution_event_ids": [x.get("event_id") for x in sells]}


def _completion_followup_resolution(root: Path, trial: dict[str, Any]) -> dict[str, Any] | None:
    """Accept only a later decision explicitly linked to the completion lot."""
    decision_id = str(trial.get("decision_id") or "")
    opening_id = str(trial.get("_linked_execution_id") or "")
    code = str(trial.get("candidate_code") or "")
    if not decision_id or not opening_id or not code:
        return None
    directory = root / "events" / "decisions"
    candidates = []
    for path in sorted(directory.glob("*.json")) if directory.exists() else []:
        event = _load(path, {})
        if str(event.get("candidate_code") or (event.get("formal_decision") or {}).get("candidate_code") or "") != code:
            continue
        links = {
            str(event.get("linked_decision_id") or ""),
            str(event.get("prior_decision_id") or ""),
            str(event.get("source_trade_event_id") or ""),
            str(event.get("linked_trade_event_id") or ""),
        }
        if decision_id not in links and opening_id not in links:
            continue
        when = parse_time(event.get("decision_time_beijing"))
        if when is None:
            continue
        formal = event.get("formal_decision") or {}
        text = str(formal.get("lifecycle") or event.get("lifecycle") or "")
        if event.get("hypothesis_closed") or str(formal.get("hypothesis_status") or "").upper() == "CLOSED":
            status = "FAILED_EXIT_EVALUATION" if any(token in text for token in ("退出", "失败")) else "RESOLVED"
        elif ("Confirm" in text or "确认部署" in text) and not re.search(r"不(?:升级|进入|建议|允许)Confirm|未(?:升级|达到|通过)|暂缓|若|如果", text):
            status = "CONFIRM_EVALUATION"
        else:
            continue
        candidates.append((when, status, event))
    if not candidates:
        return None
    _, status, event = max(candidates, key=lambda item: item[0])
    return {"status": status, "decision_id": event.get("decision_id"),
            "decision_time_beijing": event.get("decision_time_beijing", "")}


def current_lifecycle_items(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Choose one current row per security; keep historical lots separately."""
    by_code = {}
    for row in rows:
        code = str(row.get("security_code") or "").strip()
        if not code:
            continue
        previous = by_code.get(code)
        if previous is None or str(row.get("start_market_date") or "") > str(previous.get("start_market_date") or ""):
            by_code[code] = row
    return list(by_code.values())


def build_lifecycle_projection(root: Path, as_of_market_date: str | None = None) -> dict[str, Any]:
    calendar = _load(root / "config" / "market" / "a_share_trading_calendar_2026.json", {})
    current = _load(root / "data" / "state" / "CURRENT.json", {})
    market_date = as_of_market_date or str(current.get("market_date") or "")
    try:
        as_of = date.fromisoformat(market_date)
    except ValueError:
        as_of = datetime.now(SHANGHAI).date()
    executions = _executions(root)
    account = _load(root / "data" / "state" / "account_fact.json", {})
    position_by_code = {
        str(item.get("code") or "").strip(): item
        for item in (account.get("positions") or [])
        if str(item.get("code") or "").strip()
    }
    account_positions = account.get("positions")
    account_positions_present = isinstance(account_positions, list) and bool(account_positions)
    trials = []
    seen_opening_events: set[str] = set()
    # Confirm buys must never seed Trial recovery, including text fallback.
    openings = [x for x in executions if x.get("lifecycle") != "Confirm"]
    for decision in (
        _formal_decisions(root)
        + _completion_trial_decisions(root, openings)
        + _state_sync_trial_decisions(root, openings)
    ):
        candidate_code = str(decision.get("candidate_code") or "").strip()
        # A Trial lifecycle starts from an executed BUY only.  A formal
        # decision may also be linked to a SELL (for example a risk-reduction
        # execution); that exit event must never manufacture a new Trial.
        linked = [
            x for x in openings
            if (
                str(x.get("side") or x.get("action") or "").upper() == "BUY"
                and (not candidate_code or str(x.get("code") or "").strip() == candidate_code)
                and (
                    str(x.get("linked_decision_id") or "") == str(decision.get("decision_id") or "")
                    or (not x.get("linked_decision_id") and x.get("hypothesis_id") and x.get("hypothesis_id") == decision.get("hypothesis_id"))
                    or (decision.get("_completion_trial") and str(x.get("event_id") or "") == str(decision.get("_linked_execution_id") or ""))
                )
            )
        ]
        if decision.get("_completion_trial") or decision.get("_state_sync_trial"):
            linked = [x for x in linked if x.get("event_id") == decision.get("_linked_execution_id")]
        if not linked:
            # A decision alone is not a real position lifecycle.
            continue
        execution = min(linked, key=lambda x: str(x.get("execution_date") or x.get("confirmed_at_beijing") or ""))
        current_position = position_by_code.get(str(execution.get("code") or candidate_code).strip(), {})
        # Lifecycle is an ETF-strategy projection, not a generic trade ledger.
        # Stock/base-position trades stay in account facts and never enter
        # the ETF Trial/Confirm projection.
        # Production account projections provide the asset-type boundary.
        # Isolated unit fixtures exercise decision/trade facts without account
        # positions; missing fixture state must not look like a non-ETF position.
        if account_positions_present and str(current_position.get("asset_type") or "").upper() not in {"ETF", "ETF_FUND"}:
            continue
        opening_event_id = str(execution.get("event_id") or "")
        if opening_event_id and opening_event_id in seen_opening_events:
            continue
        if opening_event_id:
            seen_opening_events.add(opening_event_id)
        start = str(execution.get("execution_date") or str(execution.get("confirmed_at_beijing") or "")[:10])
        try:
            start_date = date.fromisoformat(start)
        except ValueError:
            continue
        t_plus = trading_day_offset(start_date, as_of, calendar)
        mandatory = add_trading_days(start_date, 3, calendar)
        decision_with_due = dict(decision, mandatory_decision_market_date=mandatory.isoformat())
        resolution = ((_completion_followup_resolution(root, decision)
                       or _completion_explicit_exit(root, decision, executions)
                       # A completion trial can be closed by a later,
                       # separately linked sell when it is the only opening
                       # lot. Reuse the canonical attribution guard.
                      or _resolution(root, decision_with_due, as_of, executions))
                      if decision.get("_completion_trial") else _resolution(root, decision_with_due, as_of, executions))
        # An absent account position snapshot is not proof that the position is zero.
        # Only an explicitly present production position row with quantity <= 0
        # may resolve a lifecycle through CURRENT_POSITION_ZERO.
        current_quantity = float(current_position.get("quantity") or 0)
        if account_positions_present and current_position and current_quantity <= 0 and resolution is None:
            resolution = {
                "status": "RESOLVED",
                "resolution_reason": "CURRENT_POSITION_ZERO",
                "resolution_event_ids": [],
            }
        resolved = resolution is not None
        trials.append({
            "source_decision_id": decision.get("decision_id"),
            "source_trade_event_id": execution.get("event_id"),
            "hypothesis_id": decision.get("hypothesis_id"),
            "hypothesis_link_status": "RESOLVED" if decision.get("hypothesis_id") else "UNRESOLVED",
            "hypothesis_evidence": decision.get("hypothesis_evidence"),
            "security_code": decision.get("candidate_code") or execution.get("code"),
            "security_name": decision.get("candidate_name") or execution.get("name"),
            "lifecycle": "Trial",
            "lifecycle_status": "RESOLVED" if resolved else "ACTIVE_TRIAL",
            "hypothesis_status": resolution.get("status") if resolution else "OPEN",
            "start_market_date": start_date.isoformat(),
            "current_market_date": market_date,
            "current_t_plus": t_plus,
            "mandatory_decision_market_date": mandatory.isoformat(),
            "decision_due": bool(not resolved and t_plus is not None and as_of >= mandatory),
            "overdue": bool(not resolved and as_of > mandatory),
            "next_lifecycle_node": "RESOLVED" if resolved else "TRADE_MANDATORY_LIFECYCLE_NODE:T+3",
            "resolution": resolution,
            "decision_coverage_status": (
                "RESOLVED_BY_LATER_FORMAL_DECISION" if resolution and resolution.get("resolution_reason") == "LATEST_FORMAL_DECISION_COVERAGE"
                else "RESOLVED_BY_EXECUTION" if resolution
                else "NO_LATER_FORMAL_COVERAGE"
            ),
            "lifecycle_status_explanation": (
                "已由后续正式判断覆盖，仍保留历史Trial身份；不自动生成交易动作。"
                if resolution and resolution.get("resolution_reason") == "LATEST_FORMAL_DECISION_COVERAGE"
                else "已由可归属的完整卖出事实结案；不自动生成交易动作。"
                if resolution
                else "尚未找到该Trial在强制节点后的可归属正式决议或完整卖出事实；状态保持开放，逾期只表示应补做正式决议。"
            ),
            "execution_status": execution.get("execution_status"),
        })
    # Only upgrade an unambiguous, still-held opening. Keep both source IDs.
    by_id = {x.get("event_id"): x for x in executions}
    for buy in executions:
        if not buy.get("_confirm_upgrade") or buy.get("side") != "BUY" or not buy.get("event_id"):
            continue
        code = buy["code"]
        when = parse_time(buy.get("executed_at_beijing"))
        position = position_by_code.get(code, {})
        if not when or when.date() > as_of or position.get("asset_type") not in {"ETF", "ETF_FUND"}:
            continue
        # Decision coverage ends the Trial decision obligation, not the lot.
        # Allow a proven upgrade to that still-held lot, never an explicit exit.
        candidates = [
            row for row in trials if row["security_code"] == code
            and (
                row["lifecycle_status"] == "ACTIVE_TRIAL"
                or (row.get("resolution") or {}).get("resolution_reason") == "LATEST_FORMAL_DECISION_COVERAGE"
            )
        ]
        if len(candidates) != 1:
            continue
        row = candidates[0]
        opening = by_id[row["source_trade_event_id"]]
        started = parse_time(opening.get("executed_at_beijing"))
        if not started or started >= when:
            continue
        others = [x for x in executions if x.get("code") == code and x is not opening and x is not buy
                  and (parse_time(x.get("executed_at_beijing")) or started) >= started]
        # A partial exit retains the upgrade. Never carry it across a new buy.
        if any(x.get("side") != "SELL" or (parse_time(x.get("executed_at_beijing")) or started) <= when
               for x in others):
            continue
        original = float(opening.get("quantity") or 0)
        added = float(buy.get("quantity") or 0)
        remaining = original + added - sum(float(x.get("quantity") or 0) for x in others)
        if min(original, added, remaining) <= 0 or float(position.get("quantity") or 0) != remaining:
            continue
        row.update(
            lifecycle="Confirm", lifecycle_status="ACTIVE_CONFIRM",
            trial_start_market_date=row["start_market_date"],
            trial_source_trade_event_id=row["source_trade_event_id"],
            trial_source_decision_id=row["source_decision_id"],
            source_trade_event_id=buy["event_id"], source_decision_id=buy["linked_decision_id"],
            start_market_date=when.date().isoformat(), current_t_plus=trading_day_offset(when.date(), as_of, calendar),
            mandatory_decision_market_date=None, decision_due=False, overdue=False,
            resolution=None, hypothesis_status="OPEN",
            next_lifecycle_node="CONFIRM_REVIEW", decision_coverage_status="CONFIRMED_BY_EXECUTION",
            lifecycle_status_explanation="原Trial已由正式升级决议与追加成交确认，保留原始来源。",
        )
    current_items = current_lifecycle_items(trials)
    active_trials = [x for x in current_items if x["lifecycle_status"] == "ACTIVE_TRIAL"]
    due = [x for x in active_trials if x["decision_due"]]
    return {
        "schema_version": "1.0",
        "status": "READY",
        "as_of_market_date": market_date,
        "active_lifecycles": trials,
        "active_confirm_count": sum(x["lifecycle_status"] == "ACTIVE_CONFIRM" for x in current_items),
        "active_trial_count": len(active_trials),
        "valid_trial_count": len(active_trials) - len(due),
        "decision_due_count": len(due),
        "overdue_count": sum(x["overdue"] for x in due),
        "next_mandatory_node": min((x["mandatory_decision_market_date"] for x in due), default=""),
        "calendar_path": "config/market/a_share_trading_calendar_2026.json",
        "decision_boundary": "只从正式决策与真实成交事实恢复已建立的Trial或Confirm生命周期；不从聊天、持仓代码或研究观察节点推导交易动作。",
        "node_semantics": "TRADE_MANDATORY_LIFECYCLE_NODE与RESEARCH/REVIEW_OBSERVATION_NODE分离；T+3只表示必须形成正式决议，不生成订单。",
        "read_only": True,
    }



