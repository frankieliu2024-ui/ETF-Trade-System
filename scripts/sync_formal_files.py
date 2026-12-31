from __future__ import annotations

"""Minimal idempotent maintenance for confirmed account facts.

This module updates only human-readable fact documents plus the account reference
embedded in CURRENT. It never writes rule or permission documents and never
derives orders or lifecycle actions. It is invoked after an accepted state-sync
request, so account_fact remains the machine source of truth while CURRENT keeps
an up-to-date account pointer after the core market snapshot has already been
published.
"""

import argparse
import json
import os
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path

try:
    from confirmed_trade_facts import effective_confirmed_fee_fact
except ModuleNotFoundError:
    # The production workflow imports this module as ``scripts.sync_formal_files``;
    # keep the repository-local dependency resolvable in both direct-script and
    # package-style execution without changing the projection contract.
    from scripts.confirmed_trade_facts import effective_confirmed_fee_fact
try:
    from build_stock_context import active_account_asset_codes, normalize_code, position_metric
except ModuleNotFoundError:
    from scripts.build_stock_context import active_account_asset_codes, normalize_code, position_metric
try:
    from fixed_ratio_position_metrics import refresh_fixed_ratio_metrics, position_risk_quote, risk_quote_evidence
except ModuleNotFoundError:
    from scripts.fixed_ratio_position_metrics import refresh_fixed_ratio_metrics, position_risk_quote, risk_quote_evidence
try:
    from formal_file_mutation_gateway import (
        replace_managed_block as replace_block,
        upsert_managed_line,
        write_formal_text_if_changed,
    )
except ModuleNotFoundError:
    from scripts.formal_file_mutation_gateway import (
        replace_managed_block as replace_block,
        upsert_managed_line,
        write_formal_text_if_changed,
    )
try:
    from research_artifact_contract import archive_completed_research
except ModuleNotFoundError:
    from scripts.research_artifact_contract import archive_completed_research
try:
    from lifecycle_state import build_lifecycle_projection, current_lifecycle_items
except ModuleNotFoundError:
    from scripts.lifecycle_state import build_lifecycle_projection, current_lifecycle_items


try:
    from discovery_status_projection import render_dashboard_discovery_section
except ModuleNotFoundError:
    from scripts.discovery_status_projection import render_dashboard_discovery_section


SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")
START_DASH = "<!-- AUTO_STATE_SYNC_START -->"
END_DASH = "<!-- AUTO_STATE_SYNC_END -->"
START_ARCHIVE = "<!-- AUTO_ACCOUNT_FACT_SYNC_START -->"
END_ARCHIVE = "<!-- AUTO_ACCOUNT_FACT_SYNC_END -->"
CASE_DETAILS_START = "<!-- AUTO_CASE_DETAILS_START -->"
CASE_DETAILS_END = "<!-- AUTO_CASE_DETAILS_END -->"
ROOT = Path(os.environ.get("ETF_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def money(value) -> str:
    try:
        return f"{float(value):,.2f}元"
    except (TypeError, ValueError):
        return "—"


def display_name(position: dict) -> str:
    return f"{position.get('name', '')}（{position.get('code', '')}）"


def canonical_security_display(code: str, root: Path = ROOT, fallback_name: str = "") -> str:
    """Resolve a user-facing security identity from the canonical code map.

    Dashboard projection must not maintain a second hard-coded security list.
    The monitored-universe mapping and current account facts are the existing
    machine-readable sources; an explicit name from the formal text is only a
    final fallback for newly discovered, not-yet-admitted candidates.
    """
    normalized = re.sub(r"\D", "", str(code or ""))[-6:]
    if len(normalized) != 6:
        return str(fallback_name or "").strip()
    from security_display_identity import confirmed_name
    confirmed = confirmed_name(root, normalized)
    if confirmed:
        return f"{confirmed}（{normalized}）"
    candidates: list[str] = []
    universe_path = root / "config" / "market" / "etf_monitor_universe.json"
    try:
        universe = load_json(universe_path)
        for item in universe.get("objects") or []:
            if str(item.get("code") or "").strip() == normalized:
                candidates.append(str(item.get("name") or "").strip())
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    try:
        account = load_json(root / "data" / "state" / "account_fact.json")
        for item in account.get("positions") or []:
            if str(item.get("code") or "").strip() == normalized:
                candidates.append(str(item.get("name") or "").strip())
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    name = next((item for item in candidates if item), str(fallback_name or "").strip())
    return f"{name}（{normalized}）" if name else f"{normalized}（名称尚未确认）"



def _structured_decision_from_report(event: dict) -> dict:
    """Recover Dashboard fields from the canonical frozen Formal Decision body.

    Direct Scheduled Review completion events carry the immutable user-facing
    body in presentation_binding.full_content. Missing structured fields stay
    explicit rather than being guessed from discovery or account state.
    """
    binding = event.get("presentation_binding") or {}
    content = str(binding.get("full_content") or event.get("final_content") or "")
    if not content:
        return {}

    def match(patterns: tuple[str, ...], source: str = content) -> str:
        for pattern in patterns:
            found = re.search(pattern, source, flags=re.MULTILINE)
            if found:
                return found.group(1).strip()
        return ""

    def section(name: str) -> str:
        marker = f"【{name}】"
        start = content.find(marker)
        if start < 0:
            return ""
        start += len(marker)
        next_heading = re.search(r"\n【[^】]+】", content[start:])
        return content[start:start + next_heading.start()] if next_heading else content[start:]

    risk = match((
        r"^\s*[-*]?\s*风险许可[：:]\s*([^。；\n]+)",
        r"风险许可为([^。；\n]+)",
    ))
    if not risk:
        denied = []
        if re.search(r"Trial\s*不授予", content, flags=re.IGNORECASE):
            denied.append("Trial不授予")
        if re.search(r"Confirm\s*不授予", content, flags=re.IGNORECASE):
            denied.append("Confirm不授予")
        if denied:
            risk = "未单独字段化（正文明确：" + "、".join(denied) + "）"

    candidate = match((
        r"^\s*[-*]?\s*唯一主候选[：:]\s*([^。；\n]+)",
        r"候选中仅将([^，。；\n]+)",
        r"机会ETF(?:是|为)[：:]?\s*([^，。；\n]+)",
    ))
    competition = section("全市场机会与资本竞争")
    if not candidate and competition and (
        "没有合格替代机会胜出现金" in competition
        or "没有新的主候选" in competition
    ):
        candidate = "无新的主候选；现金优先"

    amount = match((
        r"建议新增部署\s*([^，。；\n]+)",
        r"建议部署金额\s*([^，。；\n]+)",
        r"新增部署金额\s*([^，。；\n]+)",
    ))
    release = match((r"实际释放\s*([^，。；\n]+)",))
    amount_action = "；".join(part for part in (
        f"新增部署{amount}" if amount else "",
        f"实际释放{release}" if release else "",
    ) if part)

    # Some frozen Formal Decision bodies intentionally expose the decision
    # only as numbered human-readable actions rather than as structured JSON.
    # Parse those explicit statements; never infer an action from holdings,
    # price, time or an execution result.
    action_section = section("最终管理动作") or section("当前正式判断")
    explicit_actions = re.findall(r"^\s*\d+[.)]\s*(.+)$", action_section, flags=re.MULTILINE)
    explicit_actions = [
        item.strip().rstrip("。；")
        for item in explicit_actions
        if any(token in item for token in ("建议", "卖出", "买入", "部署", "Trial", "Confirm"))
    ]
    if not candidate and explicit_actions:
        candidate = "；".join(explicit_actions[:4])
    if not risk and content:
        trial_state = "Trial继续" if re.search(r"Trial[^。\n]{0,30}继续", content) else ""
        confirm_state = "Confirm不升级" if re.search(r"不升级Confirm|没有Confirm持仓", content) else ""
        risk = "；".join(part for part in (trial_state, confirm_state) if part)

    reason = match((
        r"^\s*[-*]?\s*(?:最大风险或0元主因|0元主因|决定性原因)[：:]\s*([^。\n]+)",
        r"主因是([^。\n]+)",
        r"原因是([^。\n]+)",
    ))
    if not reason and competition:
        sentences = re.split(r"(?<=[。！？])", competition.strip())
        reason = next((
            sentence.strip().rstrip("。！？")
            for sentence in sentences
            if "现金" in sentence and (
                "胜出" in sentence or "优势" in sentence or "优于" in sentence
            )
        ), "")

    lifecycle = []
    holdings = section("全部实际持仓")
    for line in holdings.splitlines():
        found = re.match(r"\s*(?:[-*]\s*)?(.+?)（(\d{6})）：([^。\n]+)", line)
        if found:
            name, code, action = (part.strip() for part in found.groups())
            lifecycle.append(f"{name}（{code}）：{action}")

    data_as_of = match((
        r"^\s*[-*]?\s*决策数据时点[：:]\s*([^。；\n]+)",
        r"^\s*[-*]?\s*判断时点[：:]\s*([^。；\n]+)",
    ))
    return {
        "risk_permission": risk,
        "main_candidate": candidate,
        "amount_action": amount_action,
        "decisive_reason": reason,
        "lifecycle": "；".join(lifecycle),
        "data_as_of_beijing": data_as_of or event.get("reviewed_at_beijing") or event.get("market_date") or "",
    }



def _expected_same_day_close_account_update(decision: dict, decision_stamp, account_stamp, account: dict) -> bool:
    """A close account snapshot after an intraday decision is expected, not stale.

    Formal Decision has a 14:30 node while the broker close fact is published at
    15:00.  The later close snapshot must not make the earlier intraday decision
    look invalid merely because it was produced later.  Real account changes
    remain stale; this exception is limited to the same market date and the
    configured 15:00 close fact.
    """
    if not decision_stamp or not account_stamp:
        return False
    market_date = str(decision.get("_event_market_date") or decision.get("market_date") or "").strip()
    if not market_date or decision_stamp.astimezone(SHANGHAI).date().isoformat() != market_date:
        return False
    if account_stamp.astimezone(SHANGHAI).date().isoformat() != market_date:
        return False
    if decision_stamp.astimezone(SHANGHAI).time().isoformat(timespec="minutes") >= "15:00":
        return False
    if account_stamp.astimezone(SHANGHAI).time().isoformat(timespec="minutes") != "15:00":
        return False
    source = str(account.get("source") or "").upper()
    return "CLOSE" in source or "收盘" in source or str(account.get("capture_mode") or "").upper() == "CLOSE"

def _formal_clock_time(value: object) -> datetime | None:
    """Normalize explicit decision clocks; never substitute publication time."""
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=SHANGHAI)).astimezone(SHANGHAI)
    except (TypeError, ValueError):
        return None


def _formal_completion_clock(path: Path, event: dict, content: str) -> tuple[datetime | None, str]:
    """Read a frozen run's clock without turning prior market data into its date.

    The explicit request clock (or timestamped canonical completion filename)
    precedes body title. Legacy title drift is visible, not edited in place.
    """
    content = content.replace("\\n", "\n")
    title = re.match(r"^【ETF正式决策】\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) (?:正式判断|降级判断|超时判断)", content)
    cutoff = re.search(r"判断截止时间(?:为|[：:])\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2})", content)
    filename = re.search(r"(20\d{2}-?\d{2}-?\d{2})[-T](\d{6})", path.name)
    file_time = None
    if filename:
        day, raw = filename.group(1).replace("-", ""), filename.group(2)
        file_time = _formal_clock_time(f"{day[:4]}-{day[4:6]}-{day[6:]}T{raw[:2]}:{raw[2:4]}:{raw[4:]}+08:00")
    request_time = _formal_clock_time(event.get("requested_at_beijing"))
    explicit_cutoff = _formal_clock_time(cutoff.group(1)) if cutoff else None
    title_time = _formal_clock_time(title.group(1)) if title else None
    clock = request_time or file_time or explicit_cutoff or title_time
    note = []
    if clock:
        for name, compare in (("请求文件", file_time), ("正文截止", explicit_cutoff), ("正文标题", title_time)):
            if compare and compare.strftime("%Y-%m-%d %H:%M") != clock.strftime("%Y-%m-%d %H:%M"):
                note.append(f"{name}时点{compare.strftime('%Y-%m-%d %H:%M')}不一致")
    return clock, "；".join(note)


def latest_canonical_formal_decision(root: Path = ROOT) -> dict:
    """Return the newest canonical decision/report, explicitly marked when stale.

    Formal Decision's canonical completed report is persisted under
    ``events/reviews/formal_*.json``.  Older decision facts remain under
    ``events/decisions``.  The Dashboard must select across both existing
    canonical representations; otherwise a newer completed report is invisible
    and an older decision is projected as the latest one.
    """
    candidates = []
    paths = list((root / "events" / "decisions").glob("*.json"))
    paths += list((root / "events" / "reviews").glob("formal_*.json"))
    paths += list((root / "requests" / "live_snapshot").glob("*__scheduled_review_completion.json"))
    for path in paths:
        try:
            event = load_json(path)
        except (OSError, json.JSONDecodeError, TypeError):
            continue
        event_type = str(event.get("event_type") or "").upper()
        # Scheduled Review completions are canonical frozen Formal Decision
        # bodies, but their completion contract intentionally does not require
        # an event_type field. Accept only the explicit report type and the
        # unique user-visible body; never infer a decision from arbitrary JSON.
        is_scheduled_formal_completion = (
            str(event.get("report_type") or "").upper() == "ETF_FORMAL_DECISION"
            and bool(event.get("final_content"))
            and "【ETF正式决策】" in str(event.get("final_content"))
        )
        if event_type not in {"FORMAL_DECISION", "FORMAL_DECISION_REPORT"} and not is_scheduled_formal_completion:
            continue
        if is_scheduled_formal_completion:
            event_type = "FORMAL_DECISION_REPORT"
        decision = event.get("formal_decision") or event.get("decision") or {}
        if event_type == "FORMAL_DECISION_REPORT" and not decision:
            decision = event.get("decision_response") or {}
            if not decision:
                decision = _structured_decision_from_report(event)
        if not isinstance(decision, dict):
            continue
        if event_type == "FORMAL_DECISION_REPORT" and isinstance(decision.get("answers"), dict):
            answers = decision["answers"]
            risk = answers.get("RISK_PERMISSION") or {}
            candidate = answers.get("MAIN_CANDIDATE") or {}
            capital = answers.get("NEXT_UNIT_CAPITAL_USE") or {}
            lifecycle = []
            for key, value in answers.items():
                if not str(key).startswith("HOLDING:"):
                    continue
                code = str(key).split(":", 1)[1]
                action = value.get("final_action") if isinstance(value, dict) else value
                lifecycle.append(f"{code}：{action}")
            decision = {
                "risk_permission": risk.get("final_action"),
                "main_candidate": candidate.get("candidate_name") or candidate.get("final_action"),
                "capital_competition": {
                    "new_amount_yuan": capital.get("new_amount_yuan"),
                    "next_unit_capital_use": capital.get("final_action"),
                    "selected_state_reason": capital.get("selected_state_reason"),
                    "zero_amount_decisive_reason": capital.get("zero_amount_decisive_reason_if_zero"),
                },
                "lifecycle": "；".join(lifecycle),
                "data_as_of_beijing": event.get("reviewed_at_beijing") or event.get("market_date"),
            }
        stamp = event.get("decision_time_beijing") or event.get("decision_effective_at_beijing") or decision.get("decision_time") or decision.get("decision_effective_at_beijing") or event.get("reviewed_at_beijing") or event.get("recorded_at_beijing")
        if is_scheduled_formal_completion and path.parent.name == "live_snapshot":
            # The legacy frozen title can refer to the prior market fact date.
            # Preserve it, but use the same business clock as the day index.
            completion_time, _ = _formal_completion_clock(path, event, str(event.get("final_content") or ""))
            if completion_time:
                stamp = completion_time.isoformat()
        try:
            from datetime import datetime
            parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=SHANGHAI)
        except (TypeError, ValueError):
            continue
        event_market_date = str(event.get("market_date") or event.get("market_date_beijing") or "").strip()
        if not event_market_date:
            completion_path = str(event.get("source_completion_path") or "").strip()
            if completion_path:
                try:
                    completion = load_json(root / completion_path)
                    event_market_date = str(
                        completion.get("market_date")
                        or completion.get("market_date_beijing")
                        or ""
                    ).strip()
                except (OSError, json.JSONDecodeError, TypeError):
                    event_market_date = ""
        if not event_market_date:
            event_market_date = str(parsed.astimezone(SHANGHAI).date())
        candidates.append((parsed, str(path), decision, event_market_date))
    if not candidates:
        return {}
    parsed, event_path, decision, event_market_date = max(
        candidates, key=lambda item: (item[0], item[1])
    )
    decision = dict(decision)
    decision["_event_market_date"] = event_market_date
    decision["_decision_path"] = event_path
    decision["_decision_stamp"] = parsed.isoformat()

    # A past execution remains historical when later confirmed account facts
    # invalidate its lifecycle. This is a validity guard, not a new state source.
    try:
        account = load_json(root / "data" / "state" / "account_fact.json")
    except (OSError, json.JSONDecodeError, TypeError):
        account = {}
    current_codes = {str(p.get("code") or "").strip() for p in account.get("positions") or [] if str(p.get("code") or "").strip()}
    lifecycle = decision.get("lifecycle")
    lifecycle_text = json.dumps(lifecycle, ensure_ascii=False) if isinstance(lifecycle, (dict, list)) else str(lifecycle or "")
    lifecycle_codes = set(re.findall(r"(?<!\d)(\d{6})(?!\d)", lifecycle_text))
    account_time = str(account.get("updated_at") or "")
    stale_reasons = []
    if current_codes and lifecycle_codes and not lifecycle_codes.issubset(current_codes):
        stale_reasons.append("正式决策生命周期包含当前账户已退出标的")
    if account_time:
        try:
            account_stamp = datetime.fromisoformat(account_time.replace("Z", "+00:00"))
            if account_stamp.tzinfo is None:
                account_stamp = account_stamp.replace(tzinfo=SHANGHAI)
            if account_stamp > parsed and not _expected_same_day_close_account_update(decision, parsed, account_stamp, account):
                stale_reasons.append("正式决策早于最新账户事实；该账户变化尚未纳入本次正式判断")
        except (TypeError, ValueError):
            pass
    decision["_current_applicability"] = "HISTORICAL" if stale_reasons else "CURRENT"
    decision["_stale_reason"] = "；".join(dict.fromkeys(stale_reasons))
    lifecycle = decision.get("lifecycle")
    if isinstance(lifecycle, dict):
        lifecycle = "；".join(f"{key}：{value}" for key, value in lifecycle.items())
    competition = decision.get("capital_competition") if isinstance(decision.get("capital_competition"), dict) else {}
    amount = competition.get("new_amount_yuan")
    canonical_use = str(decision.get("next_unit_capital_use") or competition.get("next_unit_capital_use") or "").strip()
    if decision.get("amount_action") or decision.get("action"):
        amount_action = decision.get("amount_action") or decision.get("action")
    elif canonical_use:
        amount_text = ""
        if amount not in (None, ""):
            try:
                amount_text = f"；新增金额{float(amount):,.2f}元"
            except (TypeError, ValueError):
                amount_text = ""
        amount_action = canonical_use + amount_text
    else:
        amount_action = "未提供"
    decisive_reason = (
        decision.get("decisive_reason")
        or decision.get("zero_amount_decisive_reason")
        or competition.get("zero_amount_decisive_reason")
        or competition.get("selected_state_reason")
        or "未提供"
    )
    return {
        "risk_permission": decision.get("risk_permission") or "未提供",
        "lifecycle": lifecycle or "未提供",
        "main_candidate": decision.get("main_candidate") or decision.get("candidate") or "无新的主候选。",
        "amount_action": amount_action,
        "decisive_reason": decisive_reason,
        "data_as_of_beijing": decision.get("data_as_of_beijing") or decision.get("data_as_of") or "未提供",
        "_current_applicability": decision.get("_current_applicability", "CURRENT"),
        "_stale_reason": decision.get("_stale_reason", ""),
        "_decision_stamp": decision.get("_decision_stamp", ""),
        "_decision_path": decision.get("_decision_path", ""),
        "_event_market_date": decision.get("_event_market_date", ""),
    }


def _dashboard_completion_identity(value: object) -> str:
    """Accept only an explicit completion path or namespaced completion ID."""
    text = str(value or "")
    match = re.fullmatch(
        r"(?:requests/live_snapshot/|.*/requests/live_snapshot/)([A-Za-z0-9_.+:-]+)__scheduled_review_completion\.json",
        text,
    )
    if not match:
        match = re.fullmatch(r"FORMAL_COMPLETION:([A-Za-z0-9_.+:-]+)", text)
    return f"FORMAL_COMPLETION:{match.group(1)}" if match else ""


def _dashboard_executed_fills(root: Path, market_date: str) -> list[dict]:
    """Read unique executed event facts, never copy a same-day fill onto decisions."""
    fills = []
    for path in sorted((root / "events/trades").glob("*.json")):
        try:
            event = load_json(path)
        except (OSError, ValueError, TypeError):
            continue
        if (
            str(event.get("execution_status") or "").upper() != "EXECUTED"
            or str(event.get("event_id") or "") != path.stem
            or str(event.get("replay_semantics") or "").upper() == "FACT_ENRICHMENT_ONLY"
        ):
            continue
        code = str(event.get("code") or event.get("security_code") or "").strip()
        raw_side = str(event.get("side") or "").strip().upper()
        side = ({"B": "BUY", "买": "BUY", "买入": "BUY", "S": "SELL", "卖": "SELL", "卖出": "SELL"}
                .get(raw_side, raw_side))
        if not re.fullmatch(r"\d{6}", code) or side not in {"BUY", "SELL"}:
            continue
        raw_time = event.get("executed_at_beijing") or event.get("executed_at") or event.get("execution_time_beijing")
        try:
            executed = datetime.fromisoformat(str(raw_time).replace("Z", "+00:00"))
            if executed.tzinfo is None:
                executed = executed.replace(tzinfo=SHANGHAI)
            executed = executed.astimezone(SHANGHAI)
        except (TypeError, ValueError):
            executed = None
        day = str(event.get("execution_date") or (executed.date().isoformat() if executed else ""))
        if day != market_date or (executed and executed.date().isoformat() != day):
            continue
        attribution = event.get("execution_attribution") or {}
        linked = str(event.get("linked_decision_id") or "")
        verified = str(attribution.get("decision_id") or "")
        linked = _dashboard_completion_identity(linked) or linked
        verified = _dashboard_completion_identity(verified) or verified
        decision = verified if str(attribution.get("status") or "").upper() == "READY" and (
            not linked or verified == linked
        ) else ""
        fills.append({"id": path.stem, "code": code, "side": side, "executed": executed, "decision": decision})
    return fills


def _formal_decision_index_records(root: Path, market_date: str) -> list[dict]:
    """Read compact same-day Formal Decision records from canonical events."""
    records: list[dict] = []
    seen: dict[str, dict] = {}
    for directory in (root / "events" / "reviews", root / "events" / "decisions", root / "requests" / "live_snapshot"):
        if not directory.exists():
            continue
        for path in directory.glob("*.json"):
            try:
                event = load_json(path)
            except (OSError, json.JSONDecodeError, TypeError):
                continue
            is_completion = (
                path.parent.name == "live_snapshot"
                and path.name.endswith("__scheduled_review_completion.json")
                and (
                    str(event.get("task_name") or event.get("task_id") or "").strip() == "ETF正式决策"
                    or str(event.get("report_type") or "").upper() == "ETF_FORMAL_DECISION"
                )
            )
            if is_completion:
                event = dict(event)
                event["event_type"] = "FORMAL_DECISION_REPORT"
                event["decision_time_beijing"] = event.get("requested_at_beijing")
                event["recorded_at_beijing"] = event.get("requested_at_beijing")
                event["decision_id"] = event.get("decision_id") or event.get("request_id")
                event["final_content"] = event.get("final_content") or (event.get("presentation_binding") or {}).get("full_content")
            if str(event.get("event_type") or "").upper() not in {"FORMAL_DECISION", "FORMAL_DECISION_REPORT"}:
                continue
            stamp = event.get("decision_time_beijing") or event.get("decision_effective_at_beijing") or event.get("reviewed_at_beijing") or event.get("recorded_at_beijing")
            clock_note = ""
            if is_completion:
                completion_time, clock_note = _formal_completion_clock(path, event, str(event.get("final_content") or ""))
                if completion_time:
                    stamp = completion_time.isoformat()
            try:
                parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=SHANGHAI)
                parsed = parsed.astimezone(SHANGHAI)
            except (TypeError, ValueError):
                continue
            # The index is a decision-day view.  A Formal Decision may
            # consume the prior legal market-date fact (for example a 09:02
            # pre-open decision consuming the prior close), so event market_date
            # must not replace the Beijing decision date for same-day indexing.
            event_date = parsed.date().isoformat()
            if event_date != market_date:
                continue
            identity = str(event.get("decision_id") or event.get("report_id") or event.get("task_run_id") or event.get("source_completion_path") or event.get("content_hash") or path)
            completion_identity = (
                _dashboard_completion_identity(event.get("source_completion_path"))
                or _dashboard_completion_identity(path.relative_to(root))
                or _dashboard_completion_identity(identity)
            )
            aliases = {identity}
            if completion_identity:
                aliases.add(completion_identity)
            key = completion_identity or identity
            binding = event.get("presentation_binding") or {}
            content = str(binding.get("full_content") or event.get("final_content") or "")
            decision = event.get("formal_decision") or event.get("decision") or event.get("decision_response") or {}
            if not isinstance(decision, dict):
                decision = {}
            # Direct Scheduled Review completion events may intentionally carry
            # only immutable full_content. Reuse the existing report parser for
            # projection fields; do not create a second decision fact.
            if not decision and content:
                decision = _structured_decision_from_report(event)
            answers = decision.get("answers") if isinstance(decision.get("answers"), dict) else {}
            risk = decision.get("risk_permission") or (answers.get("RISK_PERMISSION") or {}).get("final_action")
            candidate = decision.get("main_candidate") or (answers.get("MAIN_CANDIDATE") or {}).get("candidate_name")
            capital = decision.get("capital_competition") if isinstance(decision.get("capital_competition"), dict) else {}
            amount = decision.get("amount_action") or decision.get("action") or capital.get("next_unit_capital_use") or (answers.get("NEXT_UNIT_CAPITAL_USE") or {}).get("final_action")
            new_amount = capital.get("new_amount_yuan")
            if new_amount in (None, ""):
                new_amount = (answers.get("NEXT_UNIT_CAPITAL_USE") or {}).get("new_amount_yuan")
            release = decision.get("release_action") or capital.get("release_action") or "未提供"
            if not candidate and content:
                found = re.search(r"(?:唯一主候选|重点候选|最接近可执行的候选)[：:]?\s*([^。；\n]+)", content)
                candidate = found.group(1).strip() if found else ""
            if not risk and content:
                risk = "Trial不授予" if re.search(r"Trial\s*不授予", content, re.I) else ""
                if not risk and re.search(r"Confirm\s*不授予", content, re.I):
                    risk = "Confirm不授予"
            if not amount:
                found = re.search(r"建议新增部署\s*([^，。；\n]+)", content)
                amount = "新增部署" + found.group(1).strip() if found else "未提供"
            if new_amount not in (None, ""):
                try:
                    amount = f"{amount}；{float(new_amount):,.2f}元"
                except (TypeError, ValueError):
                    amount = f"{amount}；金额未结构化"
            # Project the node-level opportunity ETF separately from the
            # action summary. Only explicit formal text is accepted here;
            # Dashboard must not infer a holding or a trade.
            opportunity = ""
            # Opportunity ETF is a node-level role. Parse it only from an
            # explicit opportunity statement; never fall back to the main
            # candidate or numbered management actions, because those may be
            # holdings/observation/lifecycle actions rather than opportunities.
            for pattern in (
                r"新增机会ETF(?:保留|为|是)\s*\d*个?[：:]\s*([^，。；\n]+)",
                r"机会ETF数量\s*\d+个?[：:]\s*([^，。；\n]+)",
                r"机会ETF(?:继续保留|保留|为|是)\s*(?:\d+个?[：:]\s*)?([^，。；\n]+)",
                r"机会ETF[：:]\s*([^，。；\n]+)",
                r"([^，。；\n]+?)为当前机会ETF(?:，|,)",
            ):
                found = re.search(pattern, content)
                if found:
                    opportunity = found.group(1).strip()
                    break
            relation = "未说明"
            found = re.search(r"(?:机会关系|与上一机会关系|关系)[：:]\s*([^，。；\n]+)", content)
            if found:
                relation = found.group(1).strip()
            # Keep the action column independent from the opportunity/main
            # candidate field.  The formal report's final-management section
            # is the canonical human-readable action source.
            action_summary = ""
            action_section = re.search(
                r"【最终管理动作】\s*(.*?)(?=\n【|\Z)",
                content,
                re.S,
            )
            if action_section:
                section_text = action_section.group(1).strip()
                action_lines = [
                    re.sub(r"^\\s*\\d+[）.)、]\\s*", "", chunk).strip()
                    for chunk in re.split(r"(?:(?<=\\n)|(?<=；))\\s*(?=\\d+[）.)、])", section_text)
                    if re.sub(r"^\\s*\\d+[）.)、]\\s*", "", chunk).strip()
                ]
                action_summary = "；".join(action_lines)
            if not action_summary:
                fallback = re.search(
                    r"【当前正式判断】\\s*(.*?)(?=\\n【|\\Z)",
                    content,
                    re.S,
                )
                if fallback:
                    action_lines = [line.strip() for line in fallback.group(1).splitlines() if re.match(r"^\\s*\\d+[）.)、]", line.strip())]
                    action_summary = "；".join(action_lines)
            if not action_summary:
                snippets = re.findall(
                    r"[^。\\n]{0,80}(?:新建\[^；。\n]{0,80}Trial|Trial上限|全部卖出|全部退出|继续持有|继续验证)[^。\\n]{0,80}",
                    content,
                    flags=re.IGNORECASE,
                )
                action_summary = "；".join(snippets) or "未明确动作"
            # Explicit management actions are valid opportunity evidence even
            # when the report omits a separate opportunity heading.
            if opportunity in ("", "未形成/未结构化"):
                found = re.search(
                    r"([^；。\n]*?(?:（\d{6}）|\b\d{6}\b))[^；。\n]{0,100}?(?:建议)?新建\s*(?:[0-9,]+\s*元)?[^；。\n]{0,80}Trial",
                    action_summary,
                    flags=re.IGNORECASE,
                )
                if found:
                    opportunity = found.group(1).strip()
            # The opportunity field is a machine-consumable object identity,
            # not a copy of the numbered prose line. Remove only a leading
            # list marker; keep the canonical name(code) content unchanged.
            opportunity = re.sub(r"^\s*\d+\s*[.)、）:]\s*", "", opportunity).strip()
            # Counts of zero and explicitly negated actions are not
            # recommendations. Keep the frozen prose unchanged; sanitize only
            # the classification view used by the Dashboard.
            label_summary = re.sub(
                r"(?:不建议|暂不|不予|无需|不得|未|不)\s*(?:新建\s*Trial|(?:升级|提升|直接|新建)\s*Confirm|全部(?:退出|释放|卖出))",
                "", action_summary, flags=re.I,
            )
            label_summary = re.sub(
                r"(?:新建\s*Trial|(?:Confirm\s*升级|升级\s*Confirm|新建\s*Confirm))\s*0(?:个|笔|项)",
                "", label_summary, flags=re.I,
            )
            action_labels = []
            def positive_confirm_upgrade(text: str) -> bool:
                """Match an explicit Confirm upgrade, not a negated mention."""
                for clause in re.split(r"[。；;\n]", text):
                    if re.search(r"(?:升级\s*Confirm|Confirm\s*升级)", clause, re.I) and not re.search(
                        r"(?:不|未|暂缓|取消|禁止|不得|尚未|没有|无须|无需)[^。；;\n]{0,8}(?:升级\s*Confirm|Confirm\s*升级)",
                        clause,
                        re.I,
                    ):
                        return True
                return False
            if re.search(r"新建\s*(?:[0-9,]+\s*元)?[^；。\n]{0,80}Trial", label_summary, re.I):
                action_labels.append("新建Trial建议")
            if re.search(r"新建\s*(?:[0-9,]+\s*元)?\s*Confirm", label_summary, re.I):
                action_labels.append("新建Confirm建议")
            if re.search(r"Trial[^；。\n]{0,30}继续", label_summary, re.I):
                action_labels.append("Trial继续")
            if re.search(r"Confirm[^；。\n]{0,30}(?:继续|持有)", label_summary, re.I) and not re.search(
                r"(?:不|未|暂缓|取消|禁止|不得|尚未|没有|无须|无需)[^；。\n]{0,8}(?:升级\s*Confirm|Confirm\s*升级)",
                label_summary,
                re.I,
            ):
                action_labels.append("Confirm继续")
            if positive_confirm_upgrade(label_summary):
                action_labels.append("升级Confirm建议")
            if re.search(r"Trial[^；。\n]{0,30}(?:失败|退出|全部退出)", label_summary, re.I):
                action_labels.append("Trial失败/退出建议")
            if re.search(r"Confirm[^；。\n]{0,30}(?:失败|退出|全部退出)", label_summary, re.I):
                action_labels.append("Confirm失败/退出建议")
            if re.search(r"部分(?:释放|减持)|减持[^；。\n]{0,20}(?:份|股)", label_summary):
                action_labels.append("部分释放建议")
            if re.search(r"全部(?:释放|减持|退出)|全部卖出", label_summary):
                action_labels.append("全部退出建议")
            action_status = "、".join(dict.fromkeys(action_labels)) or "未结构化动作"
            action_items = [x.strip() for x in action_summary.split("；") if x.strip()]
            structured_actions = {
                "trial": "；".join(x for x in action_items if re.search(r"Trial", x, re.I)) or "无",
                "confirm": "；".join(x for x in action_items if re.search(r"Confirm", x, re.I)) or "无",
                "exit": "；".join(x for x in action_items if re.search(r"退出|卖出|释放|减持", x)) or "无",
                "hold": "；".join(x for x in action_items if re.search(r"继续持有|继续验证|不追加|观察", x)) or "无",
            }
            judgment_kind = str(event.get("judgment_kind") or event.get("decision_status") or event.get("assessment_status") or "").strip()
            if not judgment_kind:
                judgment_kind = "超时判断" if "超时判断" in content else ("降级判断" if "降级判断" in content else "正式判断")
            record = {"stamp": parsed, "judgment_kind": judgment_kind, "candidate": candidate or "未结构化摘要", "opportunity": opportunity or "未形成/未结构化", "opportunity_relation": relation, "action_summary": action_summary, "structured_actions": structured_actions, "action_status": action_status, "risk": risk or "未结构化", "amount": amount or "未提供", "release": release, "identity": identity, "_content": content, "attribution_aliases": sorted(aliases)}
            record.update(
                completion_readback=is_completion, completion_body_readback=bool(is_completion and content),
                event_readback=bool(not is_completion and content), clock_note=clock_note,
                source_path=path.relative_to(root).as_posix(),
                event_path="" if is_completion else path.relative_to(root).as_posix(),
                event_content="" if is_completion else content,
                event_content_mismatch=False,
                legacy_unbound=bool(is_completion and not event.get("presentation_binding") and not event.get("request_id")),
            )
            if key in seen:
                existing = seen[key]
                merged_aliases = sorted(set(existing["attribution_aliases"]) | aliases)
                completion_readback = existing["completion_readback"] or is_completion
                completion_body_readback = existing["completion_body_readback"] or bool(is_completion and content)
                event_path = existing["event_path"] or record["event_path"]
                event_content = existing["event_content"] or record["event_content"]
                frozen_content = content if is_completion and content else existing.get("_content") or content
                event_content_mismatch = bool(event_content and frozen_content and event_content != frozen_content)
                event_readback = bool(event_content and not event_content_mismatch)
                # Prefer the frozen completion's body and business clock over
                # a sparse downstream event; keep explicit event aliases.
                if (is_completion and content) or (not existing.get("_content") and content):
                    existing.update(record)
                existing.update(attribution_aliases=merged_aliases, completion_readback=completion_readback,
                                completion_body_readback=completion_body_readback, event_readback=event_readback,
                                event_path=event_path, event_content=event_content,
                                event_content_mismatch=event_content_mismatch,
                                clock_note=clock_note or existing["clock_note"])
                continue
            seen[key] = record
            records.append(record)
    records.sort(key=lambda item: (item["stamp"], item["identity"]))
    for index, item in enumerate(records):
        item["status"] = "当前判断" if index == len(records) - 1 else "已被后续判断覆盖"
    return records


def render_same_day_formal_decision_index(root: Path, account: dict) -> str:
    """Render one compact row per structured core action, without inventing actions."""
    current_path = root / "data/state/CURRENT.json"
    current = load_json(current_path) if current_path.exists() else {}
    market_date = str(
        current.get("market_date")
        or current.get("generated_at_beijing")
        or current.get("generated_at")
        or account.get("updated_at")
        or ""
    )[:10]
    fact_market_date = market_date
    # A genuine pre-open run can precede the first market snapshot of its day.
    # The decision index follows the actual run, while retaining the prior
    # close date as market evidence. Never infer a run from a planned node.
    for path in (root / "requests/live_snapshot").glob("*formal*__scheduled_review_completion.json"):
        name_clock, _ = _formal_completion_clock(path, {}, "")
        if not name_clock or name_clock.date().isoformat() <= market_date:
            continue
        try:
            completion = load_json(path)
            content = str(completion.get("final_content") or "")
            clock, _ = _formal_completion_clock(path, completion, content)
            if (completion.get("report_type") == "ETF_FORMAL_DECISION" and clock and content
                    and "【ETF正式决策】" in content
                    and clock.date() == name_clock.date()):
                market_date = clock.date().isoformat()
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    records = _formal_decision_index_records(root, market_date) if market_date else []
    unreadable = []
    # A malformed, explicitly named Formal Decision completion is evidence of
    # a readback/archival fault, not of a completed run with zero actions.
    for path in sorted((root / "requests/live_snapshot").glob("*formal*__scheduled_review_completion.json")):
        clock, _ = _formal_completion_clock(path, {}, "")
        if not clock or clock.date().isoformat() != market_date:
            continue
        try:
            candidate = load_json(path)
            if isinstance(candidate, dict):
                continue
        except (OSError, json.JSONDecodeError, TypeError):
            pass
        unreadable.append(f"- {clock.strftime('%H:%M')}：发现正式决策完成记录路径，内容无法回读（归档异常）；实际运行未确认。")
    date_description = f"市场日期：{market_date or '未确认'}"
    if fact_market_date and market_date != fact_market_date:
        date_description = f"正式决策日期：{market_date}；市场日期：{fact_market_date}（最近合法行情）"
    lines = ["### 当日正式决策索引", "", f"> {date_description}；这里只展示正式决策的可回读投影。", ""]
    fills = _dashboard_executed_fills(root, market_date) if market_date else []

    def unresolved_note(matched: set[str]) -> list[str]:
        unmatched = [fill for fill in fills if fill["id"] not in matched]
        if not unmatched:
            return []
        labels = "、".join(sorted({f'{fill["code"]}{"买入" if fill["side"] == "BUY" else "卖出"}' for fill in unmatched}))
        return ["", f"- 当日已确认成交但未关联到唯一正式动作：{len(unmatched)} 笔（{labels}）。不归入任何判断行。"]

    if not records:
        return "\n".join(lines + ["- 未回读到该市场日的正式决策记录；运行或归档状态尚未确认，不据此判断任务是否运行或当日是否成交。"] + unreadable + unresolved_note(set()))
    lines += [
        "仅列当日【ETF正式决策】的核心管理动作摘要；同一判断包含多个核心动作时分别列行，重试不重复计数。",
        "",
        "|时间|核心动作|主要标的|资金变化|成交状态|当前状态|",
        "|-|-|-|-|-|-|",
    ]
    def compact_target(text: str, fallback: str) -> str:
        """Return only an explicit security identity; never use full prose as target."""
        text = str(text)
        matches = re.findall(r"([^\n；。:：]{1,50})（(\d{6})）", text)
        if matches:
            raw_name, code = matches[-1]
            raw_name = re.split(r"[，,。；;\n]", raw_name)[-1]
            raw_name = re.sub(r"^\s*\d+[.)、）:]\s*", "", raw_name)
            raw_name = re.sub(r"^(?:新建|升级|直接|全部|失败并|继续|建议|卖出|买入|退出|释放|减持|持有|观察|验证|Trial|Confirm)\s*", "", raw_name, flags=re.I)
            raw_name = raw_name.strip(" ：:，,")
            return canonical_security_display(code, root, raw_name)
        # Support code-before-name, name-before-code, and colon-delimited
        # forms. These are all explicit text identities, not inferred holdings.
        bare = re.search(r"(\d{6})([^；。,，\n]+)", text)
        if bare:
            code, tail = bare.groups()
            name = re.split(r"(?:全部|继续|新建|升级|直接|失败|退出|卖出|买入|Trial|Confirm)", tail, maxsplit=1, flags=re.I)[0]
            name = re.sub(r"^[：:、)）\s]+|[：:、)）\s]+$", "", name)
            return canonical_security_display(code, root, name)
        named = re.search(r"([^；。,，\n]{2,50})[：:、\s]+(\d{6})(?!\d)", text)
        if named:
            raw_name, code = named.groups()
            raw_name = re.sub(r"^.*?(?:新建|升级|直接|全部|失败|继续|建议|卖出|买入|退出|释放|持有|观察|验证|Trial|Confirm)\s*", "", raw_name, flags=re.I)
            raw_name = raw_name.strip(" ：:，,、")
            return canonical_security_display(code, root, raw_name)
        return ""
    def action_amount(text: str, default: str) -> str:
        found = re.search(r"(?:新建|升级|直接|部署|买入)[^。；\n]{0,30}?([0-9][0-9,]*(?:\.\d+)?\s*元|[0-9][0-9,]*\s*份)", str(text), re.I)
        return found.group(1).replace(" ", "") if found else (default or "未提供")

    def action_rows(item: dict) -> list[tuple[str, str, str]]:
        summary = str(item.get("action_summary") or "")
        content = str(item.get("_content") or "").replace("\\n", "\n")
        section = re.search(r"【最终管理动作】\s*(.*?)(?=\n【|\Z)", content, re.S)
        if section:
            summary = section.group(1).strip()
        chunks = [chunk.strip(" ；") for chunk in re.split(
            r"(?m)(?=^\s*[0-9]+[.）)])|[；;](?=\s*(?:[^；;。]*?[0-9]{6}|新建|升级|直接|全部|失败|继续|不新增|不追加|不释放|观察|验证))",
            summary,
        ) if chunk.strip(" ；")]
        rows = []
        for chunk in chunks:
            text = re.sub(r"^\s*\d+[.）)、]\s*", "", chunk).strip()
            # The final prose may contain a negated action in bold. Do not
            # make it a core action just because the same phrase occurs.
            text = re.sub(r"(?:不建议|暂不|不予|无需|不得|不|未)\s*(?:[＊*]+\s*)?(?:(?:升级|提升|直接|新建|建立)\s*(?:[＊*]+\s*)?Confirm|(?:新建|建立)\s*Trial)", "", text, flags=re.I)
            text = re.sub(r"(?:新建\s*Trial|Confirm\s*升级|升级\s*Confirm|新建\s*Confirm)\s*0(?:个|笔|项)", "", text, flags=re.I)
            # Pure holding/observation/no-addition statements are deliberately
            # omitted: the index is an attention summary of capital/lifecycle
            # changing actions, not a register of every reviewed holding.
            if re.search(r"继续持有|继续观察|继续验证|不追加|不新增|不释放|观察等待", text):
                if not re.search(r"新建[^；。\n]{0,80}Trial|(?:升级|提升|直接|新建)[^；。\n]{0,80}Confirm|全部(?:退出|卖出|释放|减持)|失败[^；。\n]{0,20}退出", text, re.I):
                    continue
            target = compact_target(text, "")
            if not target:
                continue
            if re.search(r"失败[^；。\n]{0,20}退出|Trial[^；。\n]{0,20}(?:失败|退出)", text, re.I):
                rows.append(("全部退出", target, "全部退出"))
            elif re.search(r"全部(?:退出|卖出|释放|减持)|全部卖出", text):
                rows.append(("全部退出", target, "全部退出"))
            elif re.search(r"升级[^；。\n]{0,80}Confirm|提升[^；。\n]{0,80}Confirm", text, re.I):
                rows.append(("升级 Confirm", target, action_amount(text, item.get("amount"))))
            elif re.search(r"(?:直接|新建|建立)[^；。\n]{0,80}Confirm", text, re.I):
                rows.append(("直接 Confirm", target, action_amount(text, item.get("amount"))))
            elif re.search(r"新建[^；。\n]{0,80}Trial|Trial上限", text, re.I):
                rows.append(("新建 Trial", target, action_amount(text, item.get("amount"))))
        return rows

    rows = []
    run_status = []
    actions_by_identity: dict[tuple[str, str, str], set[int]] = {}
    for item in records:
        core_rows = list(dict.fromkeys(action_rows(item)))
        # Index the actual frozen decision, including hold/lifecycle decisions
        # that are not new capital actions. A legacy direct completion has no
        # independent event projection; its source is still readable. Never
        # invent an event, a platform identity, or a zero-action decision.
        if item["completion_readback"] and not item["completion_body_readback"]:
            archive = "完成记录缺正文"
        elif item["event_content_mismatch"]:
            archive = "事件与冻结正文不一致"
        elif item["event_readback"]:
            archive = "正式事件已归档"
        elif item["event_path"]:
            archive = "事件正文待核"
        elif item["legacy_unbound"]:
            archive = "正文直读，独立事件未生成"
        else:
            archive = "正文已归档，事件投影待核"
        note = "；" + item["clock_note"] if item["clock_note"] else ""
        content = str(item.get("_content") or "").replace("\\n", "\n")
        section = re.search(r"【最终管理动作】\s*(.*?)(?=\n【|\Z)", content, re.S)
        if not section:
            section = re.search(r"【当前正式判断】\s*(.*?)(?=\n【|\Z)", content, re.S)
        source = item.get("source_path") or item.get("event_path")
        clock = item["stamp"].strftime("%H:%M")
        label = f"[{clock} 正式判断]({source})" if source else f"{clock} 正式判断"
        event_link = f" ([事件]({item['event_path']}))" if item.get("event_path") else ""
        run_status.append(f"- {label} · {archive}{event_link}{note}")
        if section:
            for line in section.group(1).splitlines():
                line = re.sub(r"^\s*\d+[.）)、]\s*", "", line).strip()
                if line:
                    run_status.append(f"  - {line}")
        else:
            run_status.append("  - 正文未提供可定位的管理动作段，具体判断见原文。")
        for core_action, target, action_funding in core_rows:
            side = "SELL" if core_action == "全部退出" else "BUY"
            code_match = re.search(r"（(\d{6})）", target)
            code = code_match.group(1) if code_match else ""
            if code:
                for alias in item["attribution_aliases"]:
                    actions_by_identity.setdefault((alias, code, side), set()).add(len(rows))
            # Keep the action's explicit security identity with the row. The
            # previous implementation attached status at decision-record level,
            # so any later decision for any other ETF marked this row as
            # "已被后续判断覆盖". Coverage is only valid for a later action on
            # the same security, not for a later global decision.
            rows.append((item, core_action, target, action_funding, code))

    attributed = set()
    confirmed_rows = set()
    for fill in fills:
        candidates = actions_by_identity.get((fill["decision"], fill["code"], fill["side"]), set())
        if len(candidates) != 1 or fill["executed"] is None:
            continue
        row_idx = next(iter(candidates))
        if fill["executed"] <= rows[row_idx][0]["stamp"]:
            continue
        confirmed_rows.add(row_idx)
        attributed.add(fill["id"])

    for index, (item, core_action, target, action_funding, code) in enumerate(rows):
        funding = action_funding or (item["amount"] if core_action in {"新建 Trial", "升级 Confirm", "直接 Confirm"} else item["release"])
        if funding == "未提供" and core_action == "全部退出":
            funding = "全部退出"
        execution = "已确认成交；归因已确认" if index in confirmed_rows else "本判断未确认成交"
        later_same_security = any(
            later_code == code and later_item["stamp"] > item["stamp"]
            for later_item, _, _, _, later_code in rows[index + 1:]
        ) if code else False
        status = "已被后续判断覆盖" if later_same_security else "当前判断"
        lines.append(f"|{item['stamp'].strftime('%H:%M')}|{core_action}|{target}|{funding}|{execution}|{status}|")
    if not rows:
        # The per-run index above still contains the actual hold, lifecycle,
        # and zero-allocation conclusions. An empty capital-action table is
        # not an empty decision.
        lines = lines[:4]
    # Keep run/archival coverage independent of the six-column core-action
    # table. A no-action run or incomplete event projection must remain visible.
    lines[4:4] = ["按正式判断时点索引（以下为原正文管理动作摘录，建议与实际成交分别核对）：", *run_status, *unreadable, ""]
    return "\n".join(lines + unresolved_note(attributed))

def render_lifecycle_projection(root: Path, account: dict) -> str:
    """Render the read-only lifecycle projection consumed by the Dashboard."""
    # Lifecycle T+ advances with the current valid market date, not with the
    # timestamp of the latest broker/account snapshot. Account facts may
    # legitimately remain at the prior close while the market has moved to a
    # new trading day; using account.updated_at here freezes T+ at T+0.
    projection = build_lifecycle_projection(root)
    items = current_lifecycle_items(projection.get("active_lifecycles") or [])
    active_trials = [item for item in items if item.get("lifecycle_status") == "ACTIVE_TRIAL"]
    confirms = [item for item in items if item.get("lifecycle_status") == "ACTIVE_CONFIRM"]
    due_trials = [item for item in active_trials if item.get("decision_due") or item.get("overdue")]
    valid_trials = [item for item in active_trials if item not in due_trials]
    resolved_management = [
        item for item in items
        if item.get("lifecycle_status") == "RESOLVED"
        and str((item.get("resolution") or {}).get("status") or "") == "HOLDING_MANAGEMENT"
    ]
    lines = ["### 当前有效生命周期", "", "仅展示由正式决策与真实成交事实共同确认的只读生命周期投影；不产生交易权限或订单。", ""]
    lines += [
        f"- 有效Trial：{len(valid_trials)}个",
        f"- 到期/逾期待正式决议：{len(due_trials)}个",
        f"- 已失败并转入持仓管理：{len(resolved_management)}个",
        f"- 有效Confirm：{len(confirms)}个",
    ]
    lines += ["", "|对象|生命周期|状态|形成日期|当前T+|", "|-|-|-|-:|-:|"]
    if active_trials or confirms or resolved_management:
        for item in active_trials + confirms + resolved_management:
            resolution_status = str((item.get("resolution") or {}).get("status") or "")
            state = (
                "失败并转入持仓管理"
                if resolution_status == "HOLDING_MANAGEMENT"
                else ("逾期" if item.get("overdue") else ("待决议" if item.get("decision_due") else "有效"))
            )
            lines.append(
                f"|{item.get('security_name') or item.get('security_code')}（{item.get('security_code')}）|{item.get('lifecycle')}|"
                f"{state}|{item.get('start_market_date') or '未提供'}|T+{item.get('current_t_plus') if item.get('current_t_plus') is not None else '未计算'}|"
            )
    else:
        lines.append("|无|—|当前没有有效Trial或Confirm|—|—|")
    lines += ["", "当前持仓的事实数量以‘当前持仓事实’为准；未被生命周期投影单独列出的持仓，不得据此推断为Trial或Confirm。"]
    return "\n".join(lines)


def render_decision_projection(decision: dict) -> str:
    """Render current or historical decision without presenting stale facts as current."""
    applicability = str(decision.get("_current_applicability") or "CURRENT")
    lines = ["### 最近一次正式决策", ""]
    if applicability != "CURRENT":
        lines.extend([
            "- 当前有效性：历史正式决策（不作为当前权限或当前持仓状态）",
            f"- 历史原因：{decision.get('_stale_reason') or '已被更新账户或成交事实覆盖'}",
        ])
    lines.extend([
        f"- 风险许可：{decision.get('risk_permission', '未提供')}",
        f"- 生命周期：{decision.get('lifecycle', '未提供')}",
        f"- 唯一主候选：{decision.get('main_candidate', '无新的主候选。')}",
        f"- 金额与动作：{decision.get('amount_action', '未提供')}",
        f"- 最大风险或0元主因：{decision.get('decisive_reason', '未提供')}",
        f"- 决策数据时点：{decision.get('data_as_of_beijing', '未提供')}",
    ])
    return "\n".join(lines)


def format_position_pnl(position: dict) -> str:
    """Exact broker P&L, explicit derived estimate, or unknown; never zero fallback."""
    def num(value):
        try:
            return float(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            return None
    exact = next((position.get(k) for k in ("pnl", "holding_pnl") if position.get(k) not in (None, "")), None)
    exact_pct = next((position.get(k) for k in ("pnl_pct", "holding_pnl_pct") if position.get(k) not in (None, "")), None)
    estimated = False
    if exact is None:
        market_value, cost, quantity = (num(position.get(k)) for k in ("market_value", "cost", "quantity"))
        if market_value is not None and cost is not None and quantity is not None:
            exact = market_value - cost * quantity
            basis = cost * quantity
            exact_pct = exact / basis * 100 if basis else None
            estimated = True
    if exact is None:
        return "—"
    suffix = "（估算）" if estimated else ""
    pct = f"（{float(exact_pct):+.2f}%）" if exact_pct is not None else ""
    return f"{float(exact):,.2f}元{suffix}{pct}"


def latest_formal_risk() -> float | None:
    # Historical Known-net reviews are PIT compatibility evidence only.
    return None


def canonical_risk(equity: dict, formal_override: float | None = None) -> float | None:
    # Pure parser remains independently testable; production callers explicitly
    # supply the newest formal review value when one exists.
    if formal_override is not None:
        return float(formal_override)
    summary = equity.get("summary") or {}
    as_of = str(equity.get("as_of_transaction_date") or summary.get("as_of_transaction_date") or equity.get("replay_cutoff") or "")
    if not as_of:
        return None
    try:
        return float(summary["current_strategy_return_pct_gross"])
    except (KeyError, TypeError, ValueError):
        return None
    return None


def canonical_risk_identity(equity: dict) -> dict:
    return {
        "source": "data/state/etf_strategy_equity.json::summary.current_strategy_return_pct_gross",
        "replay_cutoff": str(equity.get("replay_cutoff") or ""),
        "trade_fact_count": (equity.get("summary") or {}).get("trade_fact_count"),
    }


def normalize_dashboard_projection(text: str, root: Path = ROOT, account: dict | None = None) -> str:
    """Keep Dashboard a current projection and repair legacy newline serialization."""
    replacement = "|ETF层当前结构|当前持仓与观察角色仅以上方‘云端实时状态（自动同步）’中的canonical account projection为准；本区块不再复制当前角色列表。|"
    if "\\n" in text:
        text = text.replace("\\n", "\n")
    lines = text.splitlines()
    cleaned = []
    in_corrections = False
    for line in lines:
        if line == "<!-- AUTO_TRADE_FACT_CORRECTIONS_START -->":
            in_corrections = True
            cleaned.append(line)
            continue
        if line == "<!-- AUTO_TRADE_FACT_CORRECTIONS_END -->":
            in_corrections = False
            cleaned.append(line)
            continue
        if not in_corrections:
            cleaned.append(line)
    lines = cleaned
    # Remove legacy risk provenance labels from the persisted Dashboard projection.
    # The canonical risk metric remains available without a stale as-of label.
    lines = [
        line for line in lines
        if not line.startswith("> ETF策略风险as-of：")
        and not line.startswith("> ETF策略风险来源：")
    ]
    lines = [
        re.sub(r"（Gross；as-of [^）]+）", "（Gross）", line)
        if "|ETF策略风险率|" in line else line
        for line in lines
    ]
    # The same-day decision index is the sole decision view. Remove legacy
    # latest-decision blocks that may have been persisted before the renderer
    # was narrowed to the index; otherwise normalization would preserve them.
    for legacy_heading in ("### 最近一次正式决策", "### 最近一次正式盘中决策", "### 最近一次正式收盘复盘"):
        while legacy_heading in lines:
            start = lines.index(legacy_heading)
            end = len(lines)
            for index in range(start + 1, len(lines)):
                if lines[index].startswith("### ") or lines[index].startswith("## "):
                    end = index
                    break
            del lines[start:end]
    for index, line in enumerate(lines):
        if "|ETF层当前结构|" in line:
            lines[index] = replacement
            break
    heading = "### 下一关键节点"
    if heading in lines:
        start = lines.index(heading)
        end = len(lines)
        for index in range(start + 1, len(lines)):
            if lines[index].startswith("## ") and lines[index] != heading:
                end = index
                break
        today = str((account or {}).get("updated_at") or "")[:10]
        next_day = "待由交易日历确定"
        try:
            calendar = load_json(root / "config/market/a_share_trading_calendar_2026.json")
            closed = set(calendar.get("closed_dates") or [])
            from datetime import date, timedelta
            cursor = date.fromisoformat(today) if today else date.today()
            for _ in range(370):
                cursor += timedelta(days=1)
                candidate = cursor.isoformat()
                if cursor.weekday() < 5 and candidate not in closed:
                    next_day = candidate
                    break
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass
        lines[start:end] = [
            heading, "",
            f"- 下一可交易节点：A股下一交易日 {next_day}（如相关动作只能在A股执行）；优先复核当前ACTIVE_TRIAL与正式行情/账户事实。",
            "- 已关闭Trial仅在下一可执行节点独立评估降低风险或退出；本投影不生成订单。",
            "- 待结算锁定资金以当前账户事实表为准。",
        ]
    lifecycle_heading = "### 当前有效生命周期"
    lifecycle_marker = "<!-- AUTO_STATE_SYNC_END -->"
    if lifecycle_heading in lines:
        start = lines.index(lifecycle_heading)
        end = next((i for i in range(start + 1, len(lines))
                    if lines[i] == lifecycle_marker or lines[i].startswith(("## ", "### "))), len(lines))
        lines[start:end] = render_lifecycle_projection(root, account or {}).splitlines() + [""]
    result = "\n".join(lines)
    # Keep the registered correction block present even when the input
    # projection had no historical correction rows.
    if "<!-- AUTO_TRADE_FACT_CORRECTIONS_START -->" not in result:
        result += "\n<!-- AUTO_TRADE_FACT_CORRECTIONS_START -->\n<!-- AUTO_TRADE_FACT_CORRECTIONS_END -->"
    return result + ("\n" if text.endswith("\n") else "")


def preserve_decision_block(existing: str) -> str:
    if START_DASH not in existing or END_DASH not in existing:
        return ""
    block = existing[existing.index(START_DASH) + len(START_DASH):existing.index(END_DASH)]
    starts = [
        block.find("### 最近一次正式决策"),
        block.find("### 最近一次正式盘中决策"),
        block.find("### 最近一次正式收盘复盘"),
    ]
    start = min([x for x in starts if x >= 0], default=-1)
    if start < 0:
        return ""
    end = block.find("同步请求：", start)
    if end < 0:
        end = len(block)
    return block[start:end].strip()


def _dashboard_fact_time(value: object, missing: str) -> str:
    stamp = str(value or "").strip()
    if not stamp:
        return missing
    try:
        from datetime import datetime, timedelta, timezone
        value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return missing
    if value.tzinfo is not None:
        value = value.astimezone(timezone(timedelta(hours=8)))
    return value.strftime("%Y-%m-%d %H:%M")


def fixed_ratio_metrics(position: dict, record: dict | None = None) -> tuple[str, str, str, str]:
    quantity = int(position.get("quantity") or 0)
    if quantity <= 0:
        return ("—", "—", "—", "无当前持仓")
    cost = float(position.get("cost") or position.get("cost_price") or 0)
    current = position_metric(position, "current_price", "last_price")
    if cost <= 0:
        return ("无法确认", "无法确认", "无法确认", "成本缺失")
    current_pct = (current - cost) / cost * 100 if current > 0 else None
    stored_high = record.get("high_water_return_pct") if isinstance(record, dict) else None
    if isinstance(record, dict) and not (record.get("coverage_as_of") or record.get("high_water_at")):
        stored_high = None
    if isinstance(record, dict) and record.get("baseline_cost") not in (None, "") and abs(float(record["baseline_cost"]) - cost) > 1e-9:
        stored_high = None
    try:
        highest_pct = max(float(stored_high), 0.0)
    except (TypeError, ValueError):
        highest_pct = None
    quote = position_risk_quote(position, record)
    drawdown = highest_pct - current_pct if quote.get("eligible") is True and current_pct is not None and highest_pct is not None else None
    coverage_as_of = str(record.get("coverage_as_of") or "").strip() if isinstance(record, dict) else ""
    snapshot_time = _dashboard_fact_time(coverage_as_of, "未覆盖")
    return (
        (f"{current_pct:+.2f}%" + ("（参考）" if quote.get("eligible") is not True else "")) if current_pct is not None else "无法确认",
        f"{highest_pct:+.2f}%" if highest_pct is not None else "无法确认",
        f"{drawdown:.2f}%" if drawdown is not None else "无法确认",
        snapshot_time,
    )


def overlay_latest_market_prices(root: Path, positions: list[dict]) -> list[dict]:
    """Overlay prices from the latest valid snapshot without changing account facts."""
    current_path = root / "data/state/CURRENT.json"
    if not current_path.exists():
        return positions
    try:
        current = load_json(current_path)
        snapshot_path = root / str(current.get("latest_snapshot") or "")
        snapshot = load_json(snapshot_path)
        if str(snapshot.get("quality_status") or "").upper() not in {"PASS", "DEGRADED"}:
            return positions
        rows = {
            str(row.get("symbol") or "").strip(): row
            for row in (snapshot.get("rows") or [])
            if isinstance(row, dict)
        }
        policy_path = root / "config/runtime_policy.json"
        fresh_max_age_seconds = int(load_json(policy_path).get("fresh_max_age_seconds", 900)) if policy_path.exists() else 900
        stock_context = load_json(root / "data/state/stock_market_context.json") if (root / "data/state/stock_market_context.json").exists() else {}
        stock_rows = stock_context.get("objects") if isinstance(stock_context, dict) else {}
        result = []
        for position in positions:
            item = dict(position)
            row = rows.get(str(item.get("code") or "").strip())
            item["fixed_ratio_quote"] = risk_quote_evidence(row, snapshot, fresh_max_age_seconds=fresh_max_age_seconds)
            if not row:
                stock_row = stock_rows.get(str(item.get("code") or "").strip()) if isinstance(stock_rows, dict) else None
                if (isinstance(stock_row, dict) and str(stock_row.get("quality_status") or "").upper() == "PASS"
                    and stock_row.get("as_of_beijing") and stock_row.get("close") is not None):
                    item["current_price"] = stock_row["close"]
                    item["last_price"] = stock_row["close"]
                    item["_market_snapshot_as_of"] = stock_row.get("as_of_beijing") or ""
                    item["_market_snapshot_quality"] = stock_row.get("quality_status") or ""
                    if stock_context.get("source_market_snapshot") == current.get("latest_snapshot"):
                        item["fixed_ratio_quote"] = risk_quote_evidence(stock_row, snapshot, observed_at=stock_context.get("generated_at"), fresh_max_age_seconds=fresh_max_age_seconds)
                    result.append(item)
                    continue
            # A failed or untimed provider row must not masquerade as the
            # current quote. Reference/last-known account values remain labeled.
            if row and str(row.get("quality_status") or "").upper() == "PASS" and row.get("as_of_beijing") and row.get("close") is not None:
                item["current_price"] = row["close"]
                item["last_price"] = row["close"]
                item["_market_snapshot_as_of"] = row.get("as_of_beijing") or ""
                item["_market_snapshot_quality"] = row.get("quality_status") or snapshot.get("quality_status") or ""
            result.append(item)
        return result
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return positions

def build_dashboard_block(account: dict, equity: dict, existing: str, root: Path = ROOT,
                          *, decision_context: dict | None = None) -> str:
    positions = overlay_latest_market_prices(root, account.get("positions") or [])
    fixed_ratio_records = refresh_fixed_ratio_metrics(root, {**account, "positions": positions, "source": "CANONICAL_MARKET_SNAPSHOT_FIXED_RATIO_REFRESH"})
    membership = active_account_asset_codes(root, account)
    etfs = [p for p in positions if normalize_code(p.get("code")) in membership["etf"]]
    stocks = [p for p in positions if normalize_code(p.get("code")) in membership["stocks"]]
    others = [p for p in positions if normalize_code(p.get("code")) in membership.get("other", set())]
    total_asset = float(account.get("total_asset") or 0)
    exposure = float(account.get("stock_market_value") or 0) / total_asset * 100 if total_asset else 0
    risk = canonical_risk(equity, latest_formal_risk())
    # E2E is the canonical consumer-safety signal: a stale or unavailable
    # reconstruction must never be rendered as a current user-visible risk.
    e2e_path = root / "data/state/e2e_status.json"
    if e2e_path.exists():
        try:
            e2e_risk = (load_json(e2e_path).get("components") or {}).get("risk") or {}
            if str(e2e_risk.get("fact_status") or "").upper() in {"STALE", "UNAVAILABLE"}:
                risk = None
        except (OSError, json.JSONDecodeError, TypeError):
            risk = None
    risk_identity = canonical_risk_identity(equity)
    risk_cutoff = risk_identity["replay_cutoff"] or "UNKNOWN"
    risk_source = risk_identity["source"]
    summary = equity.get("summary") or {}
    pending_fee_trades = [
        t for t in (account.get("trades") or [])
        if str(t.get("fee_status", "")).upper() in {"PENDING", "PENDING_CONFIRMATION", "UNKNOWN"}
    ]
    pending = bool(summary.get("unknown_fee_flag", True) or pending_fee_trades)
    fee_fact = effective_confirmed_fee_fact(root, equity.get("trades") or [])
    known_fees = fee_fact["effective_confirmed_fee_sum"]
    overlay_fees = fee_fact["executed_event_confirmed_fee_sum"]
    confirmed_account_fees = sum(float(t.get("fee") or 0) for t in (account.get("trades") or []) if str(t.get("fee_status", "")).upper() == "CONFIRMED")
    lines = [
        "## 云端实时状态（自动同步）", "",
        f"> 账户事实更新时间：{account.get('updated_at', '')}  ",
        f"> 账户事实来源：{account.get('source', '')}  ",
        f"> 账户快照批次：{account.get('account_snapshot_id', '') or '未提供'}  ",
        "> 场景：ACCOUNT_FACT_MAINTENANCE  ",
        "> 账户事实与ETF策略风险使用各自canonical provenance；本区块不推导交易权限或下单。",
        "", "|项目|最新事实|", "|-|-|",
        f"|总资产|{money(account.get('total_asset'))}|",
        f"|股票市值|{money(account.get('stock_market_value'))}|",
        f"|账面现金|{money(account.get('cash'))}|",
        f"|待结算锁定资金|{money(account.get('reserved_cash_for_settlement', 0))}|",
        f"|可部署现金|{money(account.get('deployable_cash'))}|",
        f"|账户持仓盈亏|{money(account.get('holding_pnl'))}|",
        f"|当日盈亏|{money(account.get('daily_pnl'))}（{format(float(account['daily_pnl_pct']), '+.2f') + '%' if account.get('daily_pnl_pct') is not None else '—'}）|",
        f"|账户总风险暴露率|约{exposure:.2f}%|",
        f"|ETF策略风险率|约{risk:.4f}%（Gross）|" if risk is not None else "|ETF策略风险率|当前canonical策略权益状态缺失|",
        f"|累计已知ETF费用（有效事实）|{money(known_fees)}；已执行成交overlay {money(overlay_fees)}；待确认费用状态：{'存在' if pending else '无'}|",
        f"|账户成交列表已确认费用|{money(confirmed_account_fees)}（不含单列费用凭证；未确认不等于零费用，也不代表历史累计ETF费用）|",
    ]
    if account.get("account_summary_status") in {"LAST_BROKER_SNAPSHOT_AFTER_TRADE", "LAST_BROKER_SNAPSHOT_AFTER_PARTIAL", "PARTIAL_BROKER_SUMMARY"}:
        as_of = account.get("account_summary_as_of_beijing") or "未确认"
        lines.insert(5, f"> 账户汇总未获完整同批确认（参考时点 {as_of}）；数量及现金以各自来源为准，未确认费用不计为已知。")
        lines = [line.replace(f"约{exposure:.2f}%", "待完整账户快照确认") if "账户总风险暴露率" in line else line for line in lines]
    # Lead with decisions and lifecycle obligations without duplicating their
    # counts in a second "today" block. The formal six-column digest is intact.
    table_start = lines.index("|项目|最新事实|")
    lines = lines[:table_start] + [
        render_same_day_formal_decision_index(root, account), "",
        render_lifecycle_projection(root, account), "",
        render_dashboard_discovery_section(root, decision_context=decision_context), "",
        "### 账户资金与风险", "",
    ] + lines[table_start:] + [
        "", "### 当前持仓事实", "",
        "券商浮盈按页首账户时点。行情收益率按本行现价与成本计算；行情未覆盖时，现价回用账户值，不标成最新行情。报价时间和高水位覆盖时间均为北京时间，分别显示，不能互相补填。标注“参考”的报价不更新高水位，固定比例回落幅度无法确认。",
        "",
        "|标的|数量|成本|现价|券商市值|券商浮动盈亏|现价较成本|最高收益率|回落幅度|报价时点|高水位覆盖时点|", "|-|-:|-:|-:|-:|-:|-:|-:|-:|-:|-:|",
    ]
    for p in positions:
        if int(p.get("quantity") or 0) <= 0:
            continue
        code = str(p.get("code") or "").strip()
        current_return, highest_return, drawdown, snapshot_time = fixed_ratio_metrics(
            p, fixed_ratio_records.get(code)
        )
        quote_time = _dashboard_fact_time(p.get("_market_snapshot_as_of"), "无行情报价")
        # Keep each column bound to its canonical semantic source.  In
        # particular, high-water return is never allowed to fall back to
        # account P&L or any monetary field.
        cost = p.get("cost") if p.get("cost") is not None else p.get("cost_price")
        price = p.get("current_price") if p.get("current_price") is not None else p.get("last_price")
        cost_label = f"{float(cost):.3f}" if cost is not None else "—"
        price_label = f"{float(price):.3f}" if price is not None and float(price) > 0 else "—"
        lines.append(
            f"|{display_name(p)}|{int(p.get('quantity') or 0):,}|"
            f"{cost_label}|"
            f"{price_label}|"
            f"{money(p.get('market_value'))}|{format_position_pnl(p)}|"
            f"{current_return}|{highest_return}|{drawdown}|{quote_time}|{snapshot_time}|"
        )
    held_codes = membership["etf"]
    observed = [
        f"{item.get('name') or item.get('code')}（{item.get('code')}）"
        for item in (load_json(root / "config/market/etf_monitor_universe.json").get("objects") or [])
        if str(item.get("identity_role") or "").upper() == "OBSERVATION"
        and str(item.get('code') or "") not in held_codes
    ]
    lines += [
        "", f"持仓ETF：{'、'.join(display_name(p) for p in etfs) or '无'}。",
        f"账户个股：{'、'.join(display_name(p) for p in stocks) or '无'}。",
        f"账户其他证券：{'、'.join(display_name(p) for p in others) or '无'}。",
        "",
        "### 观察ETF",
        "",
        f"观察ETF：{'、'.join(observed) or '无'}。",
        "观察ETF是跨节点监测角色，不是本节点机会排序，也不授予交易资格。",
    ]
    return "\n".join(lines)


def update_experience(text: str, account: dict) -> tuple[str, int]:
    changed = 0
    for trade in account.get("trades") or []:
        if str(trade.get("fee_status", "")).upper() != "CONFIRMED":
            continue
        code = str(trade.get("code") or "")
        action = str(trade.get("action") or "")
        quantity = str(int(trade.get("quantity") or 0))
        price = str(trade.get("price") or "")
        date = str(trade.get("trade_time") or "")[:10]
        lines = text.splitlines()
        action_upper = action.upper()
        action_tokens = {action, "买入" if action_upper in {"BUY", "B"} else "", "卖出" if action_upper in {"SELL", "S"} else ""}
        normalized_quantity = quantity.replace(",", "")
        normalized_price = f"{float(trade.get('price')):.3f}" if trade.get('price') is not None else price
        for i, line in enumerate(lines):
            normalized_line = line.replace(",", "")
            action_match = any(token and token in line for token in action_tokens)
            price_match = price in line or normalized_price in line
            if not (line.startswith("|") and date in line and code in line and action_match and normalized_quantity in normalized_line and price_match):
                continue
            parts = line.split("|")
            if len(parts) < 10:
                continue
            fee = trade.get("fee")
            amount = trade.get("amount", trade.get("gross_amount"))
            parts[8] = f"{float(fee):.2f}" if fee is not None else parts[8]
            parts[9] = f"−{float(amount):,.2f}" if action.upper() in {"BUY", "买入"} else f"{float(amount):,.2f}"
            note = parts[10].strip()
            marker = "费用已确认" if str(fee) else "费用待确认"
            if marker not in note:
                note = (note + "；" if note else "") + marker
            parts[10] = note
            lines[i] = "|".join(parts)
            changed += 1
            break
        text = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    return text, changed


def reconcile_case_detail_projections(root: Path, text: str) -> tuple[str, int]:
    """Reconcile missing CASE headings from canonical review mappings.

    The review/event files are the source of attribution truth; this function
    only repairs the human-readable CASE projection.  It is deliberately
    idempotent and creates no CASE for an ineligible or unmapped execution.
    """
    review_dir = root / "events" / "reviews"
    trade_dir = root / "events" / "trades"
    if not review_dir.exists() or not trade_dir.exists():
        return text, 0
    event_by_id = {}
    for path in trade_dir.glob("*.json"):
        try:
            event = load_json(path)
        except (OSError, ValueError, TypeError):
            continue
        event_id = str(event.get("event_id") or "").strip()
        if event_id and str(event.get("execution_status") or "").upper()!="SUPERSEDED":
            event_by_id[event_id] = event

    mappings = {}
    def collect(value):
        if isinstance(value, dict):
            event_id = str(value.get("trade_event_id") or "").strip()
            case_id = str(value.get("case_id") or "").strip()
            if event_id and case_id and event_id in event_by_id:
                mappings.setdefault(case_id, (event_id, value))
            for child in value.values():
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    for path in sorted(review_dir.glob("*.json")):
        try:
            review = load_json(path)
        except (OSError, ValueError, TypeError):
            continue
        collect(review.get("review", {}).get("case_mapping", {}))
    if not mappings:
        return text, 0

    existing = set(re.findall(r"^### .*?(CASE-\d{8}-\d{2})", text, re.MULTILINE))
    missing = [case_id for case_id in sorted(mappings) if case_id not in existing]
    if not missing:
        return text, 0

    next_ordinal = max(
        [int(value) for value in re.findall(r"^### 2\.(\d+) CASE-", text, re.MULTILINE)]
        or [2]
    ) + 1
    updated = text
    repaired = 0
    for case_id in missing:
        event_id, mapping = mappings[case_id]
        event = event_by_id[event_id]
        name = str(event.get("name") or event.get("object") or event.get("code") or "成交对象")
        code = str(event.get("code") or mapping.get("security_code") or "")
        confirmed = str(event.get("confirmed_at_beijing") or event.get("executed_at_beijing") or "")
        side = str(event.get("side") or event.get("action") or "")
        quantity = event.get("quantity")
        price = event.get("price")
        heading = f"### 2.{next_ordinal} {case_id}：{name}（{code}）成交闭环登记"
        entry = "\n".join([
            heading,
            "- 背景／生命周期：由已发布成交事件与正式复盘归属映射形成；本条只登记客观归属。",
            f"- 关键证据：成交事件 {event_id}；成交时间 {confirmed or '未提供'}；归属理由：{mapping.get('mapping_reason') or '已发布映射'}。",
            f"- 执行：{side}{quantity if quantity is not None else '未提供'}份，成交价{price if price is not None else '未提供'}。",
            "- 结果：已形成成交与CASE归属的可回读投影；不据此推断事前判断质量。",
            "- 判断质量：未在本维护步骤重新评价。",
            "- 执行质量：未在本维护步骤重新评价。",
            "- 风险收益质量：未在本维护步骤重新评价。",
            "- 资本使用效率：未在本维护步骤重新评价。",
            "- 最终结果／反事实：待独立复盘事实提供，不在本步骤推断。",
            "- 经验：本条为缺失正式投影的幂等补齐；后续复盘可在此CASE下追加事实。",
        ])
        if CASE_DETAILS_START not in updated:
            raise ValueError("canonical CASE detail managed block is missing")
        updated = upsert_managed_line(
            updated, CASE_DETAILS_START, CASE_DETAILS_END, case_id, entry,
            before_heading="## 3. 历史研究与专项回测",
        )
        text = updated
        repaired += 1
        next_ordinal += 1
    return text, repaired


def build_archive_fact_block(account: dict) -> str:
    trades = account.get("trades") or []
    trade_lines = []
    for trade in trades:
        if str(trade.get("fee_status", "")).upper() != "CONFIRMED":
            continue
        trade_lines.append(
            f"- {trade.get('object', trade.get('name', ''))}（{trade.get('code', '')}）"
            f"：{trade.get('action', '')}{int(trade.get('quantity') or 0)}份，"
            f"成交价{trade.get('price')}，成交本金{money(trade.get('gross_amount'))}，"
            f"已确认费用{money(trade.get('fee'))}，资金发生额{money(trade.get('amount'))}。"
        )
    if not trade_lines:
        trade_lines.append("- 本次账户事实未新增已确认费用的成交记录。")
    return "\n".join([
        "### 账户事实增量维护（仅客观事实）",
        f"- 账户事实确认时间：{account.get('updated_at', '')}",
        f"- 来源：{account.get('source', '')}",
        f"- 账户快照批次：{account.get('account_snapshot_id', '') or '未提供'}",
        f"- 总资产：{money(account.get('total_asset'))}；账面现金：{money(account.get('cash'))}；"
        f"待结算锁定资金：{money(account.get('reserved_cash_for_settlement'))}；"
        f"可部署现金：{money(account.get('deployable_cash'))}；持仓数量沿用最新确认账户事实。",
        *trade_lines,
        "- 本区块不生成交易权限、买卖建议或MASTER修改；未确认费用不写入已知费用。",
    ])


def sync_current_account_reference(root: Path, account: dict) -> bool:
    path = root / "data/state/CURRENT.json"
    if not path.exists():
        return False
    current = load_json(path)
    changed = False
    wanted = {
        "account_fact_path": "data/state/account_fact.json",
        "account_fact_updated_at": account.get("updated_at"),
        "account_fact_status": account.get("status"),
        "account_fact_source": account.get("source"),
        "account_snapshot_id": account.get("account_snapshot_id"),
        "account_snapshot_version": account.get("account_snapshot_version"),
    }
    for key, value in wanted.items():
        if current.get(key) != value:
            current[key] = value
            changed = True
    # Keep the nested mirror and the top-level reference on the same canonical
    # account batch.  The formal projection maintenance path is replayable and
    # must repair both representations even when an earlier state-sync request
    # stopped after persisting account_fact.json.
    mirror_keys = (
        "status", "updated_at", "source", "cash",
        "reserved_cash_for_settlement", "deployable_cash",
        "settlement_constraint_status", "account_snapshot_id",
        "account_snapshot_version", "account_summary_status", "account_summary_as_of_beijing",
        "account_positions_status", "cash_fact_status", "cash_precision",
    )
    mirror = {key: account.get(key, "") for key in mirror_keys}
    for key, value in mirror.items():
        if (current.get("account_fact") or {}).get(key) != value:
            changed = True
            break
    if current.get("account_fact") != mirror:
        current["account_fact"] = mirror
        changed = True
    for key, value in {
        "settlement_obligations": account.get("settlement_obligations") or [],
        "reserved_cash_for_settlement": account.get("reserved_cash_for_settlement", 0),
        "deployable_cash": account.get("deployable_cash"),
        "needs_account_update": account.get("status") != "VALID",
    }.items():
        if current.get(key) != value:
            current[key] = value
            changed = True
    if changed:
        path.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return changed


def sync_formal_files(
    root: Path = ROOT,
    account: dict | None = None,
    defer_dashboard: bool = False,
) -> dict:
    account = account or load_json(root / "data/state/account_fact.json")
    dashboard_result = (
        {"dashboard_changed": False, "dashboard_deferred": True}
        if defer_dashboard
        else sync_dashboard_projection(root, account)
    )
    dash_changed = dashboard_result["dashboard_changed"]
    equity_path = root / "data/state/etf_strategy_equity.json"
    equity = load_json(equity_path) if equity_path.exists() else {"summary": {}}
    archive_path = root / "ETF市场行情档案_2026.md"
    experience_path = root / "ETF交易复盘与经验库_2026.md"

    existing_archive = archive_path.read_text(encoding="utf-8")
    new_archive = replace_block(existing_archive, START_ARCHIVE, END_ARCHIVE, build_archive_fact_block(account), before_heading="## 6. 历史Excel与专项数据来源")
    archive_changed = new_archive != existing_archive
    if archive_changed:
        write_formal_text_if_changed(root, archive_path.name, new_archive)

    existing_experience = experience_path.read_text(encoding="utf-8")
    new_experience, experience_updates = update_experience(existing_experience, account)
    new_experience, case_projections_repaired = reconcile_case_detail_projections(root, new_experience)
    experience_changed = new_experience != existing_experience
    if experience_changed:
        write_formal_text_if_changed(root, experience_path.name, new_experience)

    current_changed = sync_current_account_reference(root, account)
    research_archive_changed = archive_completed_research(root)
    return {
        "dashboard_changed": dash_changed,
        "dashboard_deferred": bool(defer_dashboard),
        "archive_changed": archive_changed,
        "experience_changed": experience_changed,
        "experience_fee_rows_updated": experience_updates,
        "case_projections_repaired": case_projections_repaired,
        "current_account_reference_changed": current_changed,
        "completed_research_archive_changed": research_archive_changed,
    }


def load_intraday_trade_overlay(root: Path, account: dict) -> dict:
    """Apply the protected intraday trade projection to Dashboard only."""
    path = root / "data/state/intraday_trade_overlay.json"
    try:
        overlay = load_json(path)
    except (OSError, json.JSONDecodeError, TypeError):
        return account
    if str(overlay.get("status") or "").upper() != "ACTIVE":
        return account
    # Legacy overlays are not an independent account owner. An overlay
    # without an exact canonical base cannot override a newer broker snapshot.
    if not overlay.get("base_account_updated_at") or overlay.get("base_account_updated_at") != account.get("updated_at"):
        return account
    if overlay.get("positions") != account.get("positions"):
        return account
    projected = json.loads(json.dumps(account or {}))
    if isinstance(overlay.get("positions"), list):
        projected["positions"] = overlay["positions"]
    projected["intraday_projection_mode"] = "TRADE_OVERLAY"
    projected["intraday_projection_source"] = overlay.get("source") or "BROKER_TRADE_SCREENSHOT"
    return projected


def sync_dashboard_projection(root: Path = ROOT, account: dict | None = None,
                              *, decision_context: dict | None = None) -> dict:
    """Maintain factual Dashboard projection without creating business actions."""
    account = account or load_json(root / "data/state/account_fact.json")
    account = load_intraday_trade_overlay(root, account)
    equity_path = root / "data/state/etf_strategy_equity.json"
    equity = load_json(equity_path) if equity_path.exists() else {"summary": {}}
    dash_path = root / "ETF当前状态_DASHBOARD.md"
    existing_dash = dash_path.read_text(encoding="utf-8")
    new_dash = replace_block(existing_dash, START_DASH, END_DASH, build_dashboard_block(account, equity, existing_dash, root, decision_context=decision_context), after_heading=True)
    new_dash = normalize_dashboard_projection(new_dash, root, account)
    changed = write_formal_text_if_changed(root, dash_path.name, new_dash) if new_dash != existing_dash else False
    return {"dashboard_changed": changed, "projection_scope": "FACTUAL_STATE_ONLY", "trade_authority": False}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(ROOT))
    args = parser.parse_args()
    root = Path(args.root).resolve()
    result = sync_formal_files(root)
    print(json.dumps({"ok": True, **result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


