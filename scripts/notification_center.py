from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from notification_materiality_guard import decision_critical_blockage

try:
    from user_visible_presentation import validate_user_visible_content
except ModuleNotFoundError:
    from scripts.user_visible_presentation import validate_user_visible_content

ROOT = Path(os.environ.get("ETF_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()
STATE = ROOT / "data" / "state"
TZ = timezone(timedelta(hours=8))
PUSHPLUS_URL = "https://www.pushplus.plus/send"

# Formal completion mode is a process-wide delivery boundary shared by validation and projection.
def strict_formal_completion_enabled() -> bool:
    return os.environ.get("FORMAL_COMPLETION_EVENT", "").strip().lower() == "true"
HISTORY_LIMIT = 50
OPPORTUNITY_STATUSES = {"无机会", "观察机会", "Trial机会", "Confirm机会"}
RISK_PERMISSIONS = ("禁止新增", "允许Confirm", "允许Trial")
FORMAL_EVENT_MAX_AGE_MINUTES = 45
ACCOUNT_EVENT_MAX_AGE_MINUTES = 30
MIN_UNEXPLAINED_CASH_DELTA_YUAN = 10.0
TRADING_CALENDAR = ROOT / "config" / "market" / "a_share_trading_calendar_2026.json"

ACTIVE_REPORT_TYPES = {"ETF_TRADE_REVIEW", "ETF_SYSTEM_REVIEW", "ETF_FORMAL_DECISION"}
CANONICAL_REPORT_TITLES = {
    "ETF_TRADE_REVIEW": "【ETF交易复盘】",
    "ETF_SYSTEM_REVIEW": "【ETF系统复核】",
    "ETF_FORMAL_DECISION": "【ETF正式决策】",
}
HISTORICAL_REPORT_TYPES = set()
REPORT_REQUEST_DIR = ROOT / "requests" / "report_delivery"
REPORT_HANDOFF_DIR = ROOT / "requests" / "report_handoff"
REVIEW_EVENT_DIR = ROOT / "events" / "reviews"

def canonical_report_title(report_type: str) -> str:
    try:
        return CANONICAL_REPORT_TITLES[str(report_type)]
    except KeyError as exc:
        raise ValueError(f"unsupported report_type for canonical title: {report_type}") from exc

def validate_report_delivery_request(request: dict) -> tuple[bool, str]:
    """Validate a completed active formal report before shared delivery."""
    required = ("schema_version", "channel", "report_type", "report_id", "task_id",
                "generated_at", "effective_market_date", "source_actor", "source_reference",
                "title", "summary", "full_content", "idempotency_key")
    missing = [key for key in required if not str(request.get(key) or "").strip()]
    if missing: return False, "missing:" + ",".join(missing)
    if request.get("channel") != "REPORT": return False, "channel_must_be_REPORT"
    if request.get("report_type") not in ACTIVE_REPORT_TYPES: return False, "unsupported_report_type"
    if request.get("delivery_mode", "FULL_REPORT") != "FULL_REPORT": return False, "delivery_mode_must_be_FULL_REPORT"
    if request.get("no_trade_authority") is not True: return False, "no_trade_authority_must_be_true"
    # content_hash is optional audit metadata; closure is based on exact frozen-body equality.
    # content_hash is an audit field, never a delivery gate. Exact frozen-body
    # equality and identity binding remain the delivery gates.
    return True, ""

def build_report_delivery_request(*, task_id: str, task_run_id: str, report_id: str,
                                  report_type: str,
                                  effective_market_date: str, title: str, summary: str,
                                  full_content: str, source_reference: str,
                                  idempotency_key: str, generated_at: str,
                                  source_actor: str = "ChatGPT") -> dict:
    """Build the existing REPORT contract at its canonical delivery owner.

    This is schema construction only: it does not send, persist, or infer review
    facts. Producers must provide the task/run identity and frozen report body.
    """
    body = str(full_content)
    request = {
        "schema_version": "1.0", "channel": "REPORT",
        "report_type": str(report_type), "report_id": str(report_id),
        "task_id": str(task_id), "task_run_id": str(task_run_id),
        "generated_at": str(generated_at),
        "effective_market_date": str(effective_market_date),
        "source_actor": str(source_actor), "source_reference": str(source_reference),
        "title": canonical_report_title(report_type), "summary": str(summary), "full_content": body,
        "content_hash": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "idempotency_key": str(idempotency_key),
        "delivery_mode": "FULL_REPORT", "no_trade_authority": True,
    }
    valid, reason = validate_report_delivery_request(request)
    if not valid:
        raise ValueError("invalid canonical REPORT request: " + reason)
    return request


def validate_report_handoff(handoff: dict) -> tuple[bool, str]:
    """Validate the minimal delivery-only envelope from a Scheduled Review."""
    required = ("schema_version", "report_type", "task_id",
                "generated_at", "effective_market_date", "title", "summary", "full_content")
    missing = [key for key in required if not str(handoff.get(key) or "").strip()]
    if missing:
        return False, "missing:" + ",".join(missing)
    if handoff.get("schema_version") != "1.0":
        return False, "unsupported_handoff_schema"
    if handoff.get("report_type") not in ACTIVE_REPORT_TYPES:
        return False, "unsupported_report_type"
    return True, ""


def build_report_from_handoff(handoff: dict) -> dict:
    """Project a delivery-only handoff into the canonical REPORT contract in memory."""
    valid, reason = validate_report_handoff(handoff)
    if not valid:
        raise ValueError("invalid REPORT handoff: " + reason)
    report_type = str(handoff["report_type"])
    task_run_id = str(handoff["task_run_id"])
    return build_report_delivery_request(
        task_id=str(handoff["task_id"]),
        task_run_id=task_run_id,
        report_id=f"{report_type.lower()}:{task_run_id}",
        report_type=report_type,
        effective_market_date=str(handoff["effective_market_date"]),
        title=canonical_report_title(report_type),
        summary=str(handoff["summary"]),
        full_content=str(handoff["full_content"]),
        source_reference=f"scheduled-report-handoff:{task_run_id}",
        idempotency_key=f"{report_type}:{task_run_id}",
        generated_at=str(handoff["generated_at"]),
        source_actor="Scheduled Review Completion Owner",
    )


def _report_handoff_path() -> Path | None:
    raw_path = os.environ.get("REPORT_HANDOFF_PATH", "").strip()
    if not raw_path:
        return None
    path = Path(raw_path)
    return path if path.is_absolute() else ROOT / path


def _report_delivery_path() -> Path | None:
    raw_path = os.environ.get("REPORT_DELIVERY_PATH", "").strip()
    if not raw_path:
        return None
    path = Path(raw_path)
    return path if path.is_absolute() else ROOT / path


def report_delivery_validation_error() -> str | None:
    """Return an auditable validation error for an explicitly triggered REPORT."""
    if strict_formal_completion_enabled():
        return None
    handoff_path = _report_handoff_path()
    if handoff_path is not None:
        if not handoff_path.is_file():
            return "missing_report_handoff_path:" + str(handoff_path)
        handoff = read_json(handoff_path, {})
        valid, reason = validate_report_handoff(handoff)
        return None if valid else "invalid_report_handoff:" + reason
    path = _report_delivery_path()
    if path is None:
        return None
    if not path.is_file():
        return "missing_report_path:" + str(path)
    request = read_json(path, {})
    valid, reason = validate_report_delivery_request(request)
    return None if valid else "invalid_report:" + reason


def formal_decision_report_event() -> dict | None:
    """Compatibility stub: the legacy Formal Decision route is fail-closed."""
    return None


def _validate_formal_presentation_layout(content: str) -> str:
    """Validate paragraph boundaries and semantic numbering hierarchy."""
    import re
    lines = content.splitlines()
    if not lines or not lines[0].strip().startswith("【ETF正式决策】"):
        return "formal_presentation_title_not_first_line"
    heading_pattern = re.compile(r"^【[^】]+】$")
    primary_seen = False
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("【") and stripped.endswith("】"):
            if not heading_pattern.fullmatch(stripped):
                return "formal_presentation_heading_not_standalone"
            primary_seen = False
            continue
        if re.search(r"[ \t]+[（(][0-9]{1,2}[）)]", line):
            return "formal_presentation_inline_secondary_numbering"
        if re.match(r"^[0-9]{1,2}\.[^ \t\n]", stripped):
            raise ValueError("formal presentation primary numbering requires whitespace after marker")
        if re.match(r"^[（(][0-9]{1,2}[）)][^ \t\n]", stripped):
            raise ValueError("formal presentation secondary numbering requires whitespace after marker")
        if re.match(r"^[（(][0-9]{1,2}[）)]\s+", stripped):
            if not primary_seen:
                return "formal_presentation_secondary_without_primary_parent"
            if index == 0 or lines[index - 1].strip() != "":
                return "formal_presentation_numbered_items_need_blank_line"
        if re.match(r"^[0-9]{1,2}\.\s+", stripped):
            primary_seen = True
            if index == 0 or lines[index - 1].strip() != "":
                return "formal_presentation_numbered_items_need_blank_line"
    if re.search(r"(?m)^\s*[0-9]{1,2}\.\s+[^\n]+\n[0-9]{1,2}\.\s+", content):
        return "formal_presentation_primary_items_not_separate_paragraphs"
    if re.search(r"(?m)^\s*[（(][0-9]{1,2}[）)]\s+[^\n]+\n\s*[（(][0-9]{1,2}[）)]\s+", content):
        return "formal_presentation_secondary_items_not_separate_paragraphs"
    return ""


def validate_user_visible_numbering(content: str) -> str:
    """Validate the shared user-visible 1./1） hierarchy for all three ETF tasks."""
    import re
    lines = str(content or "").splitlines()
    primary_expected = 1
    secondary_expected = None
    saw_numbered = False
    heading = re.compile(r"^【[^】]+】$")
    primary = re.compile(r"^(\d+)\.\s+")
    secondary = re.compile(r"^(\d+)）\s+")
    for index, line in enumerate(lines):
        stripped = line.strip()
        if heading.fullmatch(stripped):
            primary_expected = 1
            secondary_expected = None
            continue
        m1 = primary.match(stripped)
        m2 = secondary.match(stripped)
        if not (m1 or m2):
            continue
        saw_numbered = True
        if index == 0 or lines[index - 1].strip() != "":
            return "user_visible_numbered_items_need_blank_line"
        if m1:
            number = int(m1.group(1))
            if number != primary_expected:
                return "user_visible_primary_numbering_not_sequential"
            primary_expected += 1
            secondary_expected = 1
            continue
        number = int(m2.group(1))
        if secondary_expected is None:
            return "user_visible_secondary_without_primary_parent"
        if number != secondary_expected:
            return "user_visible_secondary_numbering_not_sequential"
        secondary_expected += 1
    if not saw_numbered:
        return "user_visible_numbering_missing"
    return ""


def validate_formal_presentation_contract(envelope: dict[str, Any]) -> tuple[bool, str]:
    """Fail closed when a Formal Decision presentation is incomplete.

    The notification owner must protect the user-visible contract as well as
    request identity and content hash. Structured answers are the coverage
    source; every coded object must remain visible in the frozen report.
    The guard applies to the current shared completion handoff.
    """
    content = envelope.get("presentation_content")
    answers = (envelope.get("decision_response") or {}).get("answers")
    # Validate the frozen user-visible content regardless of whether a
    # structured decision_response is available. Formal Decision is allowed
    # to consume current-main facts directly, so absence of answers must not
    # bypass the content contract.
    if not isinstance(content, str) or not content.strip():
        return False, "formal_presentation_missing_content"
    required_headings = (
        "【判断时点与事实边界】", "【当前正式判断】", "【风险与市场状态】",
        "【三层监测】", "【全市场发现逐只评估】", "【观察ETF逐只评估】",
        "【机会ETF逐只评估】", "【全市场机会与资本竞争】", "【现金管理】",
        "【全部实际持仓】", "【最终管理动作】", "【关键风险与改变判断的条件】",
        "【信息不足在哪里】", "【执行边界】", "【置信度】",
        "【最可能出错的地方】", "【执行状态】",
    )
    # The scheduled task's live Prompt is the runtime presentation contract.
    # Accept its current section labels as well as legacy canonical labels;
    # do not weaken the separate business-semantic checks below.
    heading_aliases = {
        "【三层监测】": "【市场监测】",
        "【全市场发现逐只评估】": "【全市场发现】",
        "【观察ETF逐只评估】": "【观察ETF】",
        "【机会ETF逐只评估】": "【机会ETF】",
    }
    missing_headings = [
        heading for heading in required_headings
        if heading not in content and heading_aliases.get(heading) not in content
    ]
    if missing_headings:
        return False, "formal_presentation_missing_sections:" + ",".join(missing_headings)
    if len(content.strip()) < 1200:
        return False, "formal_presentation_below_minimum_length"
    layout_error = _validate_formal_presentation_layout(content)
    if layout_error:
        return False, layout_error
    # Formal Decision's live Prompt uses （1） subitems; keep the shared
    # validator unchanged for System Review and Trade Review.
    import re
    formal_numbering_content = re.sub(r"(?m)^(\s*)（(\d+)）(?=\s)", r"\1\2）", content)
    numbering_error = validate_user_visible_numbering(formal_numbering_content)
    if numbering_error:
        return False, numbering_error
    if "**" in content or any(term in content for term in ("canonical", "writer", "BDS", "reply_freezable", "control plane")):
        return False, "formal_presentation_internal_term_or_markdown"

    missing_objects = []
    if isinstance(answers, dict):
        for problem_id in answers:
            key = str(problem_id)
            if ":" not in key:
                continue
            code = key.split(":", 1)[1].strip()
            if code and code not in content:
                missing_objects.append(key)
    if missing_objects:
        return False, "formal_presentation_missing_objects:" + ",".join(missing_objects)
    if not any(term in content for term in ("继续持有", "持有管理", "持有观察", "小仓持有", "保留持仓", "按其他证券持有")) or "不追加" not in content:
        return False, "formal_presentation_missing_holding_addition_boundary"
    if "可释放资本" not in content or "实际新增部署" not in content:
        return False, "formal_presentation_missing_capital_boundary"
    if not any(term in content for term in ("Trial", "试探性部署")) or not any(term in content for term in ("Confirm", "确认部署")):
        return False, "formal_presentation_missing_trial_confirm_boundary"

    # Use the same canonical presentation validator as the completion builder.
    # Notification delivery must never apply a stale, second body contract.
    try:
        validate_user_visible_content(content, root=ROOT, canonical_closure_confirmed=False)
    except ValueError as exc:
        message = str(exc)
        prefix = "user-visible presentation contract failed: "
        if message.startswith(prefix):
            message = message[len(prefix):]
        return False, message.split("; ", 1)[0]
    return True, ""


def _formal_section(content: str, heading: str) -> str:
    """Return one standalone heading section from a frozen Formal Decision."""
    lines = str(content or "").splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip() == heading:
            start = index + 1
            break
    if start is None:
        return ""
    end = len(lines)
    for index in range(start, len(lines)):
        stripped = lines[index].strip()
        if stripped.startswith("【") and stripped.endswith("】"):
            end = index
            break
    return "\n".join(lines[start:end])

def formal_presentation_event() -> dict | None:
    """Formal Decision delivery is allowed only from an exact canonical review event."""
    # The former direct presentation projection is deliberately
    # disabled.  A completion event must first create and bind
    # events/reviews/formal_<occurrence_id>.json.
    return None
def report_delivery_event() -> dict | None:
    direct_path = os.environ.get("FORMAL_PRESENTATION_PATH", "").strip()
    if strict_formal_completion_enabled() and direct_path:
        return None
    direct = formal_presentation_event()
    if direct is not None:
        return direct
    # An explicitly supplied current presentation path is authoritative.
    # Never fall back to stale notification state when that direct binding is invalid.
    if direct_path:
        return None
    # A canonical Scheduled Review push must bind this occurrence to the exact
    # review event path identified by the triggering commit. Never select a
    # different event by directory order when an explicit binding is present.
    review_event_path = os.environ.get("REVIEW_EVENT_PATH", "").strip()
    if strict_formal_completion_enabled() and not review_event_path:
        # Formal Decision completion is never allowed to fall through to
        # REPORT handoff/delivery compatibility or directory scanning.
        return None
    canonical = canonical_scheduled_report_events(review_event_path or None)
    if review_event_path:
        # Prefer the exact canonical event. If the event was persisted but its
        # projection is not yet visible to the notifier, resolve only the
        # report request referenced by that same event; never scan history.
        if len(canonical) == 1:
            return canonical[0]
        candidate = Path(review_event_path)
        candidate = candidate if candidate.is_absolute() else ROOT / candidate
        event = read_json(candidate, {})
        binding = event.get("presentation_binding") or {}
        report_id = str(binding.get("report_id") or event.get("report_id") or "").strip()
        if report_id:
            report_path = REPORT_REQUEST_DIR / f"{report_id.replace(':', '__')}.json"
            request = read_json(report_path, {})
            valid, _ = validate_report_delivery_request(request)
            if valid:

                key = str(request["idempotency_key"])
                return {"key": f"report-delivery:{key}", "source_event_id": f"report-delivery:{key}",
                        "event_type": "REPORT_DELIVERY_REQUEST", "notification_channel": "REPORT",
                        "delivery_mode": "FULL_REPORT", "type": "正式报告",
                        "title": str(request["title"]), "content": str(request["full_content"]),
                        "source": str(request["source_reference"]),
                        "user_severity": "正式报告",
                        "user_action": "阅读已完成的正式ETF报告；无需交易操作",
                        "report_type": str(request["report_type"]),
                        "report_id": str(request["report_id"]),
                        "request_id": str(request["request_id"]),
                        "task_id": str(request["task_id"]),
                        "task_run_id": str(request["task_run_id"]),
                        "idempotency_key": key, "no_trade_authority": True,
                        "content_hash": hashlib.sha256(str(request["full_content"]).encode("utf-8")).hexdigest()}
        return None
    if canonical:
        return canonical[-1]
    handoff_path = _report_handoff_path()
    if handoff_path is not None:
        handoff = read_json(handoff_path, {})
        valid, _ = validate_report_handoff(handoff)
        if not valid:
            return None
        candidates = [build_report_from_handoff(handoff)]
        paths = []
    else:
        explicit_path = _report_delivery_path()
        paths = [explicit_path] if explicit_path is not None else (
            sorted(REPORT_REQUEST_DIR.glob("*.json")) if REPORT_REQUEST_DIR.exists() else []
        )
        candidates = []
    for path in paths:
        if path is None:
            continue
        request = read_json(path, {})
        valid, _ = validate_report_delivery_request(request)
        if valid:
            candidates.append(request)
    if not candidates: return None
    request = candidates[-1]
    key = str(request["idempotency_key"])
    return {"key": f"report-delivery:{key}", "source_event_id": f"report-delivery:{key}",
            "event_type": "REPORT_DELIVERY_REQUEST", "notification_channel": "REPORT",
            "delivery_mode": "FULL_REPORT", "type": "正式报告", "title": str(request["title"]),
            "content": str(request["full_content"]), "source": str(request["source_reference"]),
            "user_severity": "正式报告", "user_action": "阅读已完成的正式ETF报告；无需交易操作",
            "report_type": str(request["report_type"]), "report_id": str(request["report_id"]),
            "task_id": str(request["task_id"]), "task_run_id": str(request["task_run_id"]),
            "idempotency_key": key, "no_trade_authority": True}

def canonical_scheduled_report_events(event_path: str | None = None) -> list[dict]:
    """Project one exact canonical review event, or use legacy scan compatibility."""
    if strict_formal_completion_enabled() and not event_path:
        # Strict Formal Decision delivery must never discover a historical
        # review event when the producer did not provide the exact path.
        return []
    paths = []
    if event_path:
        candidate = Path(event_path)
        candidate = candidate if candidate.is_absolute() else ROOT / candidate
        if not candidate.is_file() or candidate.parent.resolve() != REVIEW_EVENT_DIR.resolve():
            return []
        paths = [candidate]
    elif REVIEW_EVENT_DIR.exists():
        paths = sorted(REVIEW_EVENT_DIR.glob("*.json"))

    events = []
    for path in paths:
        event = read_json(path, {})
        binding = event.get("presentation_binding")
        if not isinstance(binding, dict):
            continue
        required = ("report_type", "task_id", "full_content")
        if any(not str(binding.get(key) or "").strip() for key in required):
            continue
        report_type = str(binding["report_type"])
        content = str(binding["full_content"])
        if report_type not in ACTIVE_REPORT_TYPES or not content:
            continue
        if report_type == "ETF_FORMAL_DECISION" and validate_user_visible_numbering(content) and os.environ.get("FORCE_NOTIFICATION_RESEND", "").strip().lower() != "true":
            continue
        event_type = str(event.get("event_type") or "")
        expected_event_type = {
            "ETF_TRADE_REVIEW": "FORMAL_SCHEDULED_TRADE_REVIEW",
            "ETF_SYSTEM_REVIEW": "FORMAL_SCHEDULED_SYSTEM_REVIEW",
            "ETF_FORMAL_DECISION": "FORMAL_DECISION_REPORT",
        }[report_type]
        allowed_event_types = {expected_event_type}
        if event_type not in allowed_event_types:
            continue
        expected = hashlib.sha256(content.encode("utf-8")).hexdigest()
        # A supplied hash may be stale or absent; it is audit metadata only.
        task_run_id = str(binding.get("task_run_id") or event.get("task_run_id") or "")
        task_id = str(binding["task_id"])
        event_occurrence = str(event.get("occurrence_id") or event.get("task_run_id") or "")
        # Formal Decision has independent occurrence_id and task_run_id identities.
        # Scheduled Review legacy events may use task_run_id as their occurrence;
        # do not reject a valid Formal event merely because these identities differ.
        report_type = str(binding["report_type"])
        # Scheduled Review occurrences are independent delivery identities.
        # A stable task_run_id may legitimately contain more than one
        # occurrence; preserve the occurrence for idempotency instead of
        # rejecting the event as a mismatched task run.
        occurrence_id = event_occurrence or task_run_id
        key = f"{report_type}:{occurrence_id}"
        binding_request_id = str(binding.get("request_id") or event.get("request_id") or "").strip()
        binding_parent_request_id = str(binding.get("parent_request_id") or event.get("parent_request_id") or "").strip()
        binding_decision_id = str(binding.get("decision_id") or event.get("decision_id") or "").strip()
        event_request_id = str(event.get("request_id") or "").strip()
        event_parent_request_id = str(event.get("parent_request_id") or "").strip()
        event_decision_id = str(event.get("decision_id") or "").strip()
        binding_report_id = str(binding.get("report_id") or "").strip()
        if not binding_request_id or not binding_report_id:
            continue
        # Scheduled Review events have their own request/task occurrence
        # identity and must not be forced to invent Formal Decision fields.
        # Formal Decision keeps the stricter parent/decision identity contract.
        formal_report = report_type == "ETF_FORMAL_DECISION"
        if formal_report and (not binding_parent_request_id or not binding_decision_id):
            continue
        if event_request_id != binding_request_id:
            continue
        if formal_report and (
            event_parent_request_id != binding_parent_request_id
            or event_decision_id != binding_decision_id
        ):
            continue
        events.append({
            "key": f"report-delivery:{key}", "source_event_id": f"report-completion:{key}",
            "event_type": "REPORT_DELIVERY_REQUEST", "notification_channel": "REPORT",
            "delivery_mode": "FULL_REPORT", "type": "正式报告",
            "title": canonical_report_title(report_type),
            "content": content, "source": f"canonical-review-completion:{path.name}",
            "user_severity": "正式报告", "user_action": "阅读已完成的正式ETF报告；无需交易操作",
            "report_type": report_type, "report_id": binding_report_id, "request_id": binding_request_id,
            "parent_request_id": binding_parent_request_id if formal_report else event_parent_request_id,
            "task_id": task_id, "task_run_id": task_run_id, "idempotency_key": key,
            "no_trade_authority": True, "content_hash": expected,
        })
    return events


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def now() -> datetime:
    return datetime.now(TZ)


def parse_notification_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def human_time(value: Any, *, include_date: bool = True) -> str:
    dt = parse_notification_time(value)
    if not dt:
        return "未提供"
    return dt.strftime("%Y-%m-%d %H:%M:%S") if include_date else dt.strftime("%H:%M:%S")


def minutes_between(later: Any, earlier: Any) -> float | None:
    a, b = parse_notification_time(later), parse_notification_time(earlier)
    if not a or not b:
        return None
    return max(0.0, (a - b).total_seconds() / 60.0)


def send(token: str, title: str, content: str, *, template: str = "markdown") -> tuple[bool, dict]:
    """Send through the selected PushPlus template without changing content bytes."""
    if template not in {"markdown", "txt"}:
        raise ValueError(f"unsupported PushPlus template: {template}")
    payload = json.dumps({"token": token, "title": title, "content": content, "template": template, "channel": "wechat"}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(PUSHPLUS_URL, data=payload, headers={"Content-Type": "application/json", "User-Agent": "ETF-Trade-System/1.0"}, method="POST")
    try:
        pushplus_policy = read_json(ROOT / "config" / "runtime_policy.json", {})
        timeout = float(os.environ.get("PUSHPLUS_TIMEOUT_SECONDS", pushplus_policy.get("pushplus_timeout_seconds", 15)))
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = {"raw": raw[:500]}
            http_status = int(getattr(response, "status", None) or response.getcode())
            ok = http_status == 200 and int(body.get("code", 0) or 0) == 200
            return ok, {"http_status": http_status, "pushplus_code": body.get("code"), "pushplus_message": body.get("msg")}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, {"error": type(exc).__name__, "message": str(exc)[:300]}


def claim_provider_delivery(event: dict) -> tuple[bool, dict]:
    """Atomically claim one provider delivery across independent Actions runs."""
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repository = os.environ.get("GITHUB_REPOSITORY", "").strip()
    key = str(event.get("idempotency_key") or event.get("key") or "").strip()
    if not token or not repository or not key:
        if (os.environ.get("ETF_REQUIRE_REMOTE_NOTIFICATION_CLAIM") == "true"
                and event.get("event_type") == "REPORT_DELIVERY_REQUEST"):
            return False, {"claim": "error", "error": "remote_report_claim_identity_unavailable"}
        return True, {"claim": "local_only"}
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    path = f"requests/notification_claims/{digest}.json"
    api = f"https://api.github.com/repos/{repository}/contents/{path}"
    owner = os.environ.get("GITHUB_RUN_ID", "").strip() or "unknown"
    claim = {"schema_version": "1.0", "idempotency_key": key, "owner": owner,
             "status": "CLAIMED", "claimed_at": now().isoformat(timespec="seconds")}
    request = urllib.request.Request(
        api,
        data=json.dumps({"message": f"state: claim notification delivery {digest[:12]}",
                         "content": base64.b64encode(json.dumps(claim, ensure_ascii=False).encode()).decode(),
                         "branch": "main"}).encode(),
        headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"},
        method="PUT",
    )
    try:
        with urllib.request.urlopen(request, timeout=20):
            return True, {"claim": "claimed", "path": path, "owner": owner}
    except urllib.error.HTTPError as exc:
        if exc.code not in (409, 422):
            return False, {"claim": "error", "error": f"github_contents_http_{exc.code}"}
        get = urllib.request.Request(api, headers={"Accept": "application/vnd.github+json",
                                                   "Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(get, timeout=20) as response:
                current = json.loads(response.read().decode())
            existing = json.loads(base64.b64decode(current["content"]).decode())
            if existing.get("owner") == owner:
                return True, {"claim": "same_run_retry", "path": path, "owner": owner}
            return False, {"claim": "already_claimed", "path": path, "owner": existing.get("owner")}
        except Exception as read_error:
            return False, {"claim": "claim_read_error", "error": str(read_error)}


def display_from_code(code: str, account: dict) -> str:
    for p in account.get("positions") or []:
        if str(p.get("code") or "") == code:
            name = str(p.get("name") or "")
            return f"{name}（{code}）" if name else code
    return code or "相关交易对象"


def trade_display(event_id: str) -> str:
    event = read_json(ROOT / "events" / "trades" / f"{event_id}.json", {}) if event_id else {}
    name = str(event.get("name") or event.get("security_name") or "")
    code = str(event.get("code") or event.get("security_code") or event.get("symbol") or "")
    return f"{name}（{code}）" if name and code else (name or code or "相关交易对象")


def is_a_share_trading_day(dt: datetime) -> bool:
    local = dt.astimezone(TZ)
    if local.weekday() >= 5:
        return False
    calendar = read_json(TRADING_CALENDAR, {})
    date_text = local.date().isoformat()
    coverage_start = str(calendar.get("coverage_start") or "")
    coverage_end = str(calendar.get("coverage_end") or "")
    if not coverage_start or not coverage_end or not (coverage_start <= date_text <= coverage_end):
        return False
    return date_text not in set(calendar.get("closed_dates") or [])


def execution_confirmation_event() -> dict | None:
    recon = read_json(STATE / "execution_reconciliation.json", {})
    if str(recon.get("status") or "") != "CONFIRMATION_REQUIRED":
        return None
    matches = [x for x in (recon.get("matches") or []) if x.get("requires_user_confirmation")]
    if not matches:
        return None
    match = matches[0]
    intent = match.get("intent") or {}
    code, name = str(intent.get("code") or ""), str(intent.get("name") or "")
    target = f"{name}（{code}）" if name and code else (code or "相关ETF")
    lifecycle = str(intent.get("lifecycle") or "交易")
    side = str(intent.get("side") or "")
    date = str(match.get("suggested_execution_date") or intent.get("decision_market_date") or "")
    status = str(match.get("status") or "")
    observed = match.get("observed_account_change") or {}
    qty = observed.get("directional_quantity")
    action = "买入" if side == "BUY" else "卖出/减持"
    size_text = ""
    if isinstance(qty, (int, float)) and qty > 0:
        size_text = f"，账户净变化约{int(qty):,}份"

    if status == "MULTIPLE_OPERATIONS_REQUIRE_DETAIL":
        title = f"{target}可能有多次操作，需要补充成交明细"
        content = f"系统发现{target}与此前{lifecycle}决策有关，但现有持仓变化无法唯一还原实际成交过程。\n\n建议：请上传券商成交明细或告诉我实际买卖笔数、数量和交易日。系统不会根据最终持仓猜测成交历史。"
    elif status == "PARTIAL_EXECUTION_REQUIRES_CONFIRMATION" or str(match.get("fill_status") or "") == "PARTIAL_EXECUTION":
        title = f"{target}可能只执行了部分{lifecycle}，请确认"
        content = f"最新账户信息显示{target}{size_text}，与{date or '此前'}的{lifecycle}{action}方向一致，但规模更像部分成交。\n\n建议：请确认实际成交数量/金额和交易日；系统会按真实成交记录，不会把部分成交记成全部执行。"
    elif status == "UNLINKED_TRADE_REQUIRES_ATTRIBUTION":
        title = f"发现{target}已有成交，请确认对应哪笔决策"
        content = f"系统发现{target}已有同方向成交，但还没有明确归因到{date or '此前'}的{lifecycle}决策。\n\n建议：请确认这笔成交是否属于该决策，以及实际交易日。"
    else:
        title = f"发现{target}可能已执行{lifecycle}，请确认"
        content = f"最新账户信息显示{target}{size_text}，与{date or '此前'}的{lifecycle}{action}决策相符。\n\n建议：请确认是否按该决策执行，以及实际交易日。系统会把交易日与截图/确认日期分开记录。"
    key = f"execution-confirm:{intent.get('decision_id','')}:{code}:{status}:{date}:{qty or ''}"
    return {"key": key, "type": "成交确认", "title": title, "content": content, "source": "execution_reconciliation", "event_type": "PENDING_EXECUTION_CONFIRMATION", "related_decision_id": str(intent.get("decision_id") or ""), "security_code": code, "security_name": name, "user_severity": "需要操作", "user_action": "确认成交或补充成交明细", "confirmation_context": {"decision_id": str(intent.get("decision_id") or ""), "security_code": code, "security_name": name, "side": side, "lifecycle": lifecycle, "quantity": qty, "approx_amount_yuan": observed.get("approx_amount_yuan"), "suggested_execution_date": date, "lifecycle_t_date": match.get("suggested_lifecycle_t_date") or date}}


def _normalize_opportunity_status(decision: dict) -> str:
    status = str(decision.get("opportunity_status") or "").strip()
    if status in OPPORTUNITY_STATUSES:
        return status
    main_candidate = str(decision.get("main_candidate") or "")
    for candidate in ("Confirm机会", "Trial机会", "观察机会", "无机会"):
        if candidate in main_candidate:
            return candidate
    if "无新的主候选" in main_candidate:
        return "无机会"
    return ""


def _normalize_risk_permission(value: Any) -> str:
    text = str(value or "").strip()
    for status in RISK_PERMISSIONS:
        if status in text:
            return status
    return text


def _formal_decision_events() -> list[dict]:
    directory = ROOT / "events" / "decisions"
    rows: list[dict] = []
    for path in directory.glob("*.json") if directory.exists() else []:
        event = read_json(path, {})
        if str(event.get("event_type") or "") not in {"FORMAL_DECISION", "FORMAL_DECISION_REPORT"}:
            continue
        decision = event.get("formal_decision") or {}
        event = dict(event)
        event["_opportunity_status"] = _normalize_opportunity_status(decision)
        rows.append(event)
    rows.sort(key=lambda x: str(x.get("decision_time_beijing") or x.get("recorded_at_beijing") or ""))
    return rows


def _target_for(event: dict) -> tuple[str, str, str]:
    decision = event.get("formal_decision") or {}
    code = str(event.get("candidate_code") or decision.get("candidate_code") or "")
    name = str(event.get("candidate_name") or decision.get("candidate_name") or "")
    target = f"{name}（{code}）" if name and code else str(decision.get("main_candidate") or code or "当前主候选")
    return code, name, target


def _material_holding_action(text: str) -> bool:
    value = str(text or "")
    return any(term in value for term in ("全部退出", "降低风险", "明确合法份额"))


def _compact_amount_action(text: str) -> str:
    value = str(text or "未提供")
    if "新增0元" in value and not _material_holding_action(value) and "卖出" not in value:
        return "新增0元；现有持仓维持；现金保留。"
    return value


def _formal_market_as_of(event: dict) -> str:
    comparison = event.get("comparison_snapshot") or {}
    return str(comparison.get("as_of_beijing") or event.get("price_as_of_beijing") or "")


def _formal_account_as_of(event: dict, decision: dict) -> str:
    return str(decision.get("account_as_of_beijing") or event.get("account_as_of_beijing") or "")

def _decision_notification_details(decision: dict, status: str, target: str) -> dict:
    capital = decision.get("capital_competition") or {}
    managed = decision.get("managed_position_reviews") or []
    next_use = str(capital.get("next_unit_capital_use") or "").strip()
    zero_reason = str(capital.get("zero_amount_decisive_reason") or "").strip()
    selected_reason = str(capital.get("selected_state_reason") or "").strip()
    decisive_reason = str(decision.get("decisive_reason") or "").strip() or zero_reason or selected_reason

    new_amount = capital.get("new_amount_yuan")
    action_text = str(decision.get("amount_action") or decision.get("action") or "").strip()
    if not action_text and isinstance(new_amount, (int, float)):
        if float(new_amount) <= 0:
            action_text = f"新增0元；下一单位资本：{next_use or '现金'}。"
        else:
            action_text = f"新增{float(new_amount):,.0f}元；下一单位资本：{next_use or target}。"
    if not action_text:
        action_text = "当前正式决策未要求新的交易动作。"

    release_lines = []
    for item in capital.get("capital_release_migrations") or []:
        if not isinstance(item, dict):
            continue
        source = str(item.get("source") or "").strip()
        amount_or_quantity = str(item.get("amount_or_quantity") or "").strip()
        destination = str(item.get("destination") or "").strip()
        source_text = source + (f"（{amount_or_quantity}）" if source and amount_or_quantity else "")
        route = " → ".join(x for x in (source_text, destination) if x)
        if route:
            release_lines.append(route)
    capital_route = "；".join(release_lines) or (f"下一单位资本：{next_use}" if next_use else "")

    next_conditions = []
    for review in managed:
        if not isinstance(review, dict):
            continue
        condition = str(review.get("next_change_condition") or "").strip()
        if condition and condition not in next_conditions:
            next_conditions.append(condition)
        if len(next_conditions) >= 2:
            break
    next_validation = "；".join(next_conditions)
    if not next_validation:
        next_validation = str(decision.get("next_validation") or decision.get("next_review") or "").strip()
    if not next_validation:
        next_validation = "在下一正式复核节点重新判断机会、持仓与资本效率。"

    if status in {"Trial机会", "Confirm机会"}:
        user_action = f"如准备执行，先核对最新正式判断与金额后由用户人工执行（人工下单）；{action_text}"
    elif status == "观察机会":
        user_action = "当前仅进入观察，不下单；等待下一正式复核节点验证条件是否升级。"
    elif status == "无机会":
        user_action = f"当前无需新增；{action_text}"
    else:
        user_action = action_text

    return {
        "decisive_reason": decisive_reason or "正式决策发生实质变化，需按当前资本状态重新判断。",
        "current_action": action_text,
        "capital_route": capital_route,

        "next_validation": next_validation,
        "user_action": user_action,
    }


def formal_decision_change_event() -> dict | None:
    events = _formal_decision_events()
    if not events:
        return None
    latest = events[-1]
    decision = latest.get("formal_decision") or {}
    decision_time_raw = latest.get("decision_time_beijing") or decision.get("data_as_of_beijing")
    decision_time = parse_notification_time(decision_time_raw)
    if not decision_time or now() - decision_time > timedelta(minutes=FORMAL_EVENT_MAX_AGE_MINUTES):
        return None

    previous = events[-2] if len(events) > 1 else {}
    previous_decision = previous.get("formal_decision") or {}
    status = str(latest.get("_opportunity_status") or "")
    previous_status = str(previous.get("_opportunity_status") or "")
    code, name, target = _target_for(latest)
    previous_code, _, previous_target = _target_for(previous) if previous else ("", "", "")
    risk_permission = _normalize_risk_permission(decision.get("risk_permission"))
    previous_risk = _normalize_risk_permission(previous_decision.get("risk_permission"))
    amount_action = str(decision.get("amount_action") or decision.get("action") or "")
    previous_amount_action = str(previous_decision.get("amount_action") or previous_decision.get("action") or "")

    candidate_changed = bool(code and previous_code and code != previous_code)
    opportunity_level_changed = bool(status and previous_status and status != previous_status)
    opportunity_changed = bool(status) and (opportunity_level_changed or candidate_changed)
    risk_changed = bool(risk_permission and previous_risk and risk_permission != previous_risk)
    holding_action_now = _material_holding_action(amount_action)
    holding_action_changed = holding_action_now and amount_action != previous_amount_action

    if not (opportunity_changed or risk_changed or holding_action_changed):
        return None

    decision_id = str(latest.get("decision_id") or decision.get("decision_id") or "")
    details = _decision_notification_details(decision, status, target)
    decisive_reason = details["decisive_reason"]
    action_summary = _compact_amount_action(amount_action) if amount_action else details["current_action"]
    market_as_of_raw = _formal_market_as_of(latest)
    account_as_of_raw = _formal_account_as_of(latest, decision)
    notification_generated = now()
    market_age = minutes_between(decision_time_raw, market_as_of_raw)

    change_lines: list[str] = []
    if candidate_changed:
        change_lines.append(f"- **主候选**：{previous_target} → {target}")
    if opportunity_level_changed:
        change_lines.append(f"- **机会状态**：{previous_status} → {status}")
    elif opportunity_changed:
        change_lines.append(f"- **机会状态**：{status}（状态不变，主候选发生切换）")
    if risk_changed:
        change_lines.append(f"- **风险许可**：{previous_risk} → {risk_permission}")
    elif risk_permission:
        change_lines.append(f"- **风险许可**：{risk_permission}（未变化）")
    if holding_action_changed:
        change_lines.append(f"- **持仓动作**：{action_summary}")

    actionable = holding_action_changed or (status in {"Trial机会", "Confirm机会"} and opportunity_changed) or risk_permission == "禁止新增"
    freshness_policy = (read_json(ROOT / "config" / "runtime_policy.json", {}).get("interactive_decision_freshness") or {})
    fallback_max_age_minutes = float(freshness_policy.get("fallback_max_age_seconds", 900)) / 60.0
    outside_canonical_action_window = (
        actionable
        and market_age is not None
        and market_age > fallback_max_age_minutes
    )

    if holding_action_changed:
        title = "【持仓动作｜需处理】ETF持仓需要降低风险/退出"
        severity = "需要操作"
        user_action = details["user_action"] if details["user_action"] != details["current_action"] else f"按正式持仓动作人工执行；{details['current_action']}"
    elif status in {"Trial机会", "Confirm机会"} and opportunity_changed:
        title = f"【{status}】{target}"
        severity = "需要操作"
        user_action = details["user_action"]
    elif risk_changed:
        title = f"【风险许可变化】{previous_risk} → {risk_permission}"
        severity = "需要关注" if risk_permission != "禁止新增" else "需要操作"
        user_action = details["user_action"] if status in OPPORTUNITY_STATUSES else details["current_action"]
    elif status == "观察机会":
        title = f"【观察机会】{target}"
        severity = "需要关注"
        user_action = details["user_action"]
    elif status == "无机会":
        title = f"【机会变化】{previous_target or target}当前无机会"
        severity = "需要关注"
        user_action = details["user_action"]
    else:
        title = f"【正式决策变化】{target}"
        severity = "需要关注"
        user_action = details["user_action"]

    if outside_canonical_action_window:
        user_action = "该正式判断的A股行情已超出current runtime policy允许的盘中动作时效窗口；请先刷新最新行情并重新确认正式判断，再决定是否人工执行"

    timing_lines = [
        f"- **判断时点**：{human_time(decision_time_raw)}",
        f"- **行情依据**：{human_time(market_as_of_raw)}" if market_as_of_raw else "- **行情依据**：未单独记录",
    ]
    if market_age is not None:
        timing_lines.append(f"- **行情距判断**：约{market_age:.0f}分钟")
    if account_as_of_raw:
        timing_lines.append(f"- **账户依据**：{human_time(account_as_of_raw)}")
    timing_lines.append(f"- **通知生成**：{notification_generated.strftime('%Y-%m-%d %H:%M:%S')}")

    # Keep the producer output structured.  The canonical renderer below owns
    # all user-visible Markdown sections; embedding a pre-rendered body here
    # would make the renderer wrap the same sections a second time.
    content = decisive_reason

    return {
        "key": f"formal-change:{decision_id}",
        "type": "正式决策变化",
        "event_type": "FORMAL_DECISION_MATERIAL_CHANGE",
        "title": title,
        "content": content,
        "source": "formal_decision_event",
        "related_decision_id": decision_id,
        "security_code": code,
        "security_name": name,
        "user_severity": severity,
        "user_action": user_action,
        "confirmation_context": {
            "decision_id": decision_id,
            "security_code": code,
            "security_name": name,
            "opportunity_status": status,
            "previous_opportunity_status": previous_status,
            "previous_security_code": previous_code,
            "risk_permission": risk_permission,
            "previous_risk_permission": previous_risk,
            "holding_action_changed": holding_action_changed,
            "change_summary": change_lines,
            "action_summary": action_summary,
            "decisive_reason": decisive_reason,
            "current_action": details["current_action"],
            "capital_route": details["capital_route"],
            "next_validation": details["next_validation"],
            "timing_lines": timing_lines,
            "decision_time_beijing": str(decision_time_raw or ""),
            "market_as_of_beijing": market_as_of_raw,
            "account_as_of_beijing": account_as_of_raw,
            "market_age_minutes_at_decision": market_age,
        },
    }


def decision_event() -> dict | None:
    """Raw triggers only wake a canonical decision path; they do not duplicate it."""
    trigger = read_json(STATE / "decision_trigger.json", {})
    if not trigger.get("requires_formal_reassessment") or str(trigger.get("status") or "") not in {"TRIGGERED", "ALREADY_RECORDED"}:
        return None
    key = str(trigger.get("idempotency_key") or "")
    if not key or str(trigger.get("trigger_type") or "") != "E2E_RECOVERED":
        return None
    return {
        "key": f"decision:{key}",
        "type": "判断恢复",
        "event_type": "E2E_RECOVERED",
        "title": "【判断恢复】此前暂缓的正式判断可以继续",
        "content": "此前暂缓的正式判断所需信息已经恢复；系统将继续沿现有正式判断链处理，不生成新的交易指令。",
        "source": "decision_trigger",
        "user_severity": "需要关注",
        "user_action": "等待或查看后续正式判断；通知本身不代表成交。",
    }


def _meaningful_unreconciled_account_changes(account: dict) -> list[dict]:
    """Return only account changes that still require user confirmation.

    Reconciled IPO registrations and other explicitly settled events are
    canonical facts, not unexplained account changes.  Keep this helper as the
    single account-confirmation predicate used by the notification center and
    its reliability contract tests.
    """
    meaningful = []
    for event in account.get("account_change_events_after_confirmed_at") or []:
        if not isinstance(event, dict):
            continue
        status = str(event.get("reconciliation_status") or "").upper()
        if status in {
            "RECONCILED_BY_KNOWN_IPO_REGISTRATION",
            "RECONCILED",
            "CONFIRMED",
            "SETTLED",
        }:
            continue
        if status in {"UNRECONCILED_ACCOUNT_CHANGE", "UNKNOWN", ""}:
            meaningful.append(event)
    return meaningful


def account_confirmation_event() -> dict | None:
    """Build the canonical account-confirmation event from current account facts."""
    account = read_json(STATE / "account_fact.json", {})
    changes = _meaningful_unreconciled_account_changes(account)
    if not changes:
        return None
    details = []
    for event in changes:
        label = str(event.get("object") or event.get("code") or "未识别对象")
        delta = event.get("quantity_delta")
        suffix = f"，数量变化 {delta}" if delta not in (None, "") else ""
        details.append(f"{label}{suffix}")
    return {
        "key": "account-confirmation:" + ",".join(str(x.get("event_id") or "") for x in changes),
        "type": "账户确认",
        "event_type": "ACCOUNT_FACT_CONFIRMATION",
        "title": "【账户确认】发现未解释的持仓/资金变化",
        "content": "；".join(details),
        "source": "account_fact",
        "user_severity": "需要确认",
        "user_action": "请确认是否存在实际成交或资金划转。",
        "confirmation_context": {
            "account_event_ids": [str(x.get("event_id") or "") for x in changes],
            "security_code": str(changes[0].get("code") or ""),
        },
    }


def _pulse_records(index: dict) -> list[dict]:
    rows = []
    for day_rows in (index.get("days") or {}).values():
        if isinstance(day_rows, list):
            rows.extend(row for row in day_rows if isinstance(row, dict))
    rows.sort(key=lambda row: str(row.get("formed_at_beijing") or row.get("identity") or ""))
    return rows


def system_event() -> dict | None:
    """Return only a current-main, decision-critical system interruption."""
    diagnostic = read_json(STATE / "workflow_failure_diagnostic.json", {})
    if not isinstance(diagnostic, dict):
        return None
    blocked, reason = decision_critical_blockage()
    if not blocked or str(diagnostic.get("recommended_action") or "") != "ESCALATE_WITH_DIAGNOSTIC":
        return None
    return {
        "key": f"system:{diagnostic.get('run_id') or diagnostic.get('head_sha') or 'current'}",
        "type": "系统异常",
        "event_type": "SYSTEM_INTERRUPT",
        "title": "【系统异常】当前判断链路被关键故障阻断",
        "content": f"当前正式判断链路存在决策关键阻断（{reason}），请先处理系统故障；系统不会自动下单或调仓。",
        "source": "workflow_failure_diagnostic",
        "source_event_id": str(diagnostic.get("run_id") or diagnostic.get("head_sha") or ""),
        "user_severity": "需要处理",
        "user_action": "请先处理当前决策关键故障。",
        "confirmation_context": {
            "diagnostic_run_id": str(diagnostic.get("run_id") or ""),
            "decision_blockage_reason": reason,
        },
    }


def choose_event(mode: str) -> dict | None:
    if mode == "close": return close_account_event()
    if mode == "close-test": return close_account_event(force=True)
    # Formal Decision notifications must use the current canonical review event.
    # The legacy DECISION_EVENT_PATH/events/decisions route is deliberately disabled.
    if os.environ.get("DECISION_EVENT_PATH", "").strip():
        return None
    # An explicitly triggered REPORT must deliver that exact report.
    # Other workflow_run events retain the existing INTERRUPT precedence.
    explicit_report_binding = bool(os.environ.get("REVIEW_EVENT_PATH", "").strip())
    if strict_formal_completion_enabled() and not explicit_report_binding:
        # A Formal completion notification requires the exact current
        # events/reviews/formal_<occurrence_id>.json binding.
        return None
    if explicit_report_binding:
        # An exact Scheduled Review binding is authoritative. Never fall back to
        # an unrelated pending/action notification when the bound REPORT is
        # malformed, missing, or otherwise not projectable.
        return report_delivery_event()
    builders = (
        (report_delivery_event, execution_confirmation_event,
         formal_decision_change_event, account_confirmation_event, system_event, decision_event, formal_decision_report_event)
        if (_report_handoff_path() is not None or _report_delivery_path() is not None)
        else
        (execution_confirmation_event, formal_decision_change_event,
        account_confirmation_event, system_event, decision_event, formal_decision_report_event, report_delivery_event)
    )
    for builder in builders:
        event = builder()
        if event: return event
    return None

LIFECYCLE_STATUSES = {"CREATED", "SENT", "WAITING_CONFIRMATION", "CONFIRMED", "ARCHIVED", "EXPIRED"}
USER_ACTION_TYPES = {"成交确认", "账户确认", "收盘账户", "交易判断", "正式决策变化", "系统异常"}
NOTIFICATION_TTL_DAYS = 2


def notification_id_for(event: dict) -> str:
    source = str(event.get("source_event_id") or event.get("key") or "")
    return "notification_" + hashlib.sha256(source.encode("utf-8")).hexdigest()[:20]


def normalize_notification(event: dict, record: dict | None = None) -> dict:
    record = record or {}
    created = str(record.get("created_at") or event.get("created_at") or now().isoformat(timespec="seconds"))
    context = event.get("confirmation_context") or {}
    item = {"notification_id": str(record.get("notification_id") or event.get("notification_id") or notification_id_for(event)), "event_type": str(record.get("event_type") or event.get("event_type") or event.get("type") or "SYSTEM_EVENT"), "notification_channel": str(record.get("notification_channel") or event.get("notification_channel") or ("REPORT" if event.get("event_type") == "REPORT_DELIVERY_REQUEST" else "INTERRUPT")), "delivery_mode": str(record.get("delivery_mode") or event.get("delivery_mode") or ("FULL_REPORT" if event.get("event_type") == "REPORT_DELIVERY_REQUEST" else "COMPACT")), "source_event_id": str(record.get("source_event_id") or event.get("source_event_id") or event.get("key") or ""), "request_id": str(record.get("request_id") or event.get("request_id") or ""), "parent_request_id": str(record.get("parent_request_id") or event.get("parent_request_id") or ""), "report_id": str(record.get("report_id") or event.get("report_id") or ""), "content_hash": str(record.get("content_hash") or event.get("content_hash") or ""), "related_decision_id": str(record.get("related_decision_id") or event.get("related_decision_id") or context.get("decision_id") or ""), "security_code": str(record.get("security_code") or event.get("security_code") or context.get("security_code") or ""), "security_name": str(record.get("security_name") or event.get("security_name") or context.get("security_name") or ""), "user_severity": str(record.get("user_severity") or event.get("user_severity") or ""), "user_action": str(record.get("user_action") or event.get("user_action") or ""), "lifecycle_status": str(record.get("lifecycle_status") or record.get("status") or "CREATED"), "created_at": created, "sent_at": record.get("sent_at"), "confirmed_at": record.get("confirmed_at"), "archived_at": record.get("archived_at"), "expires_at": record.get("expires_at") or ((parse_notification_time(created) + timedelta(days=NOTIFICATION_TTL_DAYS)).isoformat(timespec="seconds") if parse_notification_time(created) else None), "title": str(record.get("title") or event.get("title") or ""), "content": str(record.get("content") or event.get("content") or ""), "source": str(record.get("source") or event.get("source") or ""), "confirmation_context": context or record.get("confirmation_context") or {}, "response": record.get("response") or {}, "last_attempted_at": record.get("last_attempted_at") or record.get("attempted_at")}

    # Preserve the identities required by the delivery dedupe gate when
    # normalizing persisted records, including legacy path-bound reports.
    for key in ("report_type", "task_id", "task_run_id", "occurrence_id",
                "idempotency_key", "provider_claim", "presentation_binding"):
        if record.get(key) not in (None, ""):
            item[key] = record[key]
        elif event.get(key) not in (None, ""):
            item[key] = event[key]
    return item


def expire_notifications(items: list[dict]) -> list[dict]:
    current = now(); out = []
    for raw in items:
        item = normalize_notification(raw, raw)
        status = str(item.get("lifecycle_status") or "")
        expiry = parse_notification_time(item.get("expires_at"))
        if status in {"SENT", "WAITING_CONFIRMATION"} and expiry and current >= expiry:
            item["lifecycle_status"] = "EXPIRED"; item["archived_at"] = item.get("archived_at") or current.isoformat(timespec="seconds")
        out.append(item)
    return out


def find_existing_notification(items: list[dict], event: dict) -> dict | None:
    """Find an active notification using the exact Formal Decision run identity."""
    report_type = str(event.get("report_type") or "")
    source = str(event.get("source_event_id") or "")
    # Old direct completions could lack request_id and were recorded under a
    # path-derived key. Match only the exact same source path and frozen body
    # (the old sender stripped outer whitespace), never similar report text.
    if source.startswith(("direct-formal-decision:", "direct-scheduled-review:")):
        body = str(event.get("content") or "")
        for item in items:
            if (str(item.get("source_event_id") or "") == source
                    and str(item.get("report_type") or "") == report_type
                    and str(item.get("content") or "").strip() == body.strip()
                    and body.strip()):
                return item
    if report_type == "ETF_FORMAL_DECISION":
        keys = ("task_run_id", "request_id", "occurrence_id", "content_hash")
        current = {key: str(event.get(key) or "").strip() for key in keys}
        # Formal Decision notifications are never reusable without the complete
        # current-run identity. This prevents NO_NOTIFICATION_NEEDED or an old
        # ALREADY_MANAGED record from suppressing a new run with identical text.
        if not all(current.values()):
            return None
        for item in items:
            if (
                str(item.get("report_type") or "") == report_type
                and all(str(item.get(key) or "").strip() == current[key] for key in keys)
            ):
                return item
        return None

    source = str(event.get("source_event_id") or event.get("key") or "")
    nid = str(event.get("notification_id") or "")
    related_decision_id = str(event.get("related_decision_id") or (event.get("confirmation_context") or {}).get("decision_id") or "")
    event_type = str(event.get("event_type") or "")
    event_account_ids = set((event.get("confirmation_context") or {}).get("account_event_ids") or [])
    for item in items:
        if nid and str(item.get("notification_id") or "") == nid:
            return item
        if source and str(item.get("source_event_id") or "") == source:
            return item
        if event_type == "FORMAL_DECISION_MATERIAL_CHANGE" and related_decision_id and str(item.get("related_decision_id") or "") == related_decision_id:
            return item
        if event_type == "ACCOUNT_FACT_CONFIRMATION" and event_account_ids:
            item_ids = set((item.get("confirmation_context") or {}).get("account_event_ids") or [])
            if event_account_ids & item_ids:
                return item
    return None


def compact_recent(item: dict) -> dict:
    return {"key": item.get("source_event_id"), "type": item.get("event_type"), "title": item.get("title"), "content": item.get("content"), "source": item.get("source"), "user_severity": item.get("user_severity"), "user_action": item.get("user_action"), "status": "SENT" if item.get("lifecycle_status") in {"SENT", "WAITING_CONFIRMATION"} else item.get("lifecycle_status"), "attempted_at": item.get("last_attempted_at") or item.get("sent_at") or item.get("created_at"), "response": item.get("response") or {}, "notification_id": item.get("notification_id"), "lifecycle_status": item.get("lifecycle_status")}


def formal_content_event(source_path: Path) -> dict | None:
    """Project one explicitly supplied FORMAL_DECISION completion event.

    The caller must supply the exact completion path.  This function never
    scans history and never accepts a BUSINESS_DECISION_SOURCE envelope.
    """
    if not source_path.is_file():
        return None
    event = read_json(source_path, {})
    binding = event.get("presentation_binding") if isinstance(event.get("presentation_binding"), dict) else {}
    task_id = str(event.get("task_id") or binding.get("task_id") or "").strip()
    task_name = str(event.get("task_name") or binding.get("task_name") or "").strip()
    report_type = str(event.get("report_type") or binding.get("report_type") or "").strip().upper()
    names = {"ETF_FORMAL_DECISION": "ETF正式决策", "ETF_TRADE_REVIEW": "ETF交易复盘",
             "ETF_SYSTEM_REVIEW": "ETF系统复核"}
    # Only the explicitly supplied frozen completion can use this path.
    # Missing optional audit metadata must not gate delivery; conflicting
    # metadata, an unsafe/mismatched request path, or a changed body must.
    declared_type = str(event.get("request_type") or "").strip().upper()
    suffix = "__scheduled_review_completion.json"
    # The task contract does not require a transport request_type. An
    # explicitly addressed, identity-bound completion is sufficient; do not
    # treat missing audit metadata as a delivery failure. Never reclassify an
    # explicitly different request type or a different task identity.
    direct_legacy = (
        not declared_type and source_path.name.endswith(suffix)
        and report_type in names and task_name == names[report_type]
        and bool(str(event.get("request_id") or "").strip())
    )
    if declared_type == "SCHEDULED_REVIEW_COMPLETION" or direct_legacy:
        semantic = names.get(report_type)
        # The exact supplied completion path can carry the unique request
        # identity even when the producer omitted the duplicate JSON field.
        # Never search for another file or invent a platform identity. A
        # supplied identity must agree with the path and any binding.
        path_request_id = source_path.name[:-len(suffix)] if source_path.name.endswith(suffix) else ""
        request_id = str(event.get("request_id") or binding.get("request_id") or path_request_id).strip()
        direct_content = event.get("final_content")
        if (not semantic or (task_name and task_name != semantic)
            or not request_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:+-]{0,199}", request_id)
            or ".." in request_id or source_path.name != request_id + suffix
            or not isinstance(direct_content, str) or not direct_content.strip()
            or not str(event.get("market_date") or "").strip()):
            return None
        if task_id in names.values() and task_id != semantic:
            return None
        for key in ("request_id", "report_type", "task_name", "task_id", "task_run_id", "occurrence_id", "market_date"):
            if event.get(key) and binding.get(key) and str(event[key]) != str(binding[key]):
                return None
        for key in ("full_content", "final_content"):
            if key in binding and binding[key] != direct_content:
                return None
        content_hash = hashlib.sha256(direct_content.encode("utf-8")).hexdigest()
        for claimed in (event.get("content_hash"), binding.get("content_hash")):
            if claimed and str(claimed).lower() != content_hash:
                return None
        # Keep the existing direct delivery keys for fully identified runs.
        # When platform fields are absent, the unique request is the fallback,
        # not a fabricated platform identity or a historical report.
        task_run_id = str(event.get("task_run_id") or binding.get("task_run_id") or "").strip()
        occurrence_id = str(event.get("occurrence_id") or binding.get("occurrence_id") or "").strip()
        business_id = task_run_id or request_id
        report_id = str(event.get("report_id") or binding.get("report_id") or (report_type + ":" + business_id))
        key_id = request_id if report_type == "ETF_FORMAL_DECISION" else business_id
        key = report_type + ":" + key_id
        return {
            "key": "report-delivery:" + key,
            "source_event_id": ("direct-formal-decision:" if report_type == "ETF_FORMAL_DECISION"
                                else "direct-scheduled-review:") + source_path.name,
            "event_type": "REPORT_DELIVERY_REQUEST", "notification_channel": "REPORT",
            "delivery_mode": "FULL_REPORT", "type": "正式报告", "title": "【" + semantic + "】",
            "content": direct_content, "source": "direct-scheduled-completion:" + source_path.name,
            "report_type": report_type, "report_id": report_id, "request_id": request_id,
            "task_name": semantic, "task_id": task_id, "task_run_id": task_run_id,
            "occurrence_id": occurrence_id, "entry_mode": str(event.get("entry_mode") or ""),
            "identity_status": "PLATFORM_BOUND" if task_id else "REQUEST_BOUND_PLATFORM_ID_UNAVAILABLE",
            "transport_metadata_status": "LEGACY_COMPLETION_WITHOUT_REQUEST_TYPE" if direct_legacy else "DECLARED_COMPLETION",
            "idempotency_key": key, "no_trade_authority": True, "content_hash": content_hash,
        }

    # The notification workflow is bound directly to the current BDS. A BDS
    # is already the immutable formal presentation source; requiring a later
    # FORMAL_DECISION event incorrectly turns a valid current decision into
    # NO_NOTIFICATION_NEEDED. Keep strict identity/hash checks for both forms.
    if str(event.get("request_type") or "") == "BUSINESS_DECISION_SOURCE":
        binding = event.get("presentation_binding")
        if not isinstance(binding, dict):
            return None
        content = event.get("presentation_content")
        request_id = str(event.get("request_id") or "").strip()
        parent_request_id = str(event.get("parent_request_id") or "").strip()
        decision_id = str(event.get("decision_id") or "").strip()
        report_id = str(binding.get("report_id") or "").strip()
        content_hash = str(event.get("content_hash") or event.get("content_sha256") or "").strip()
        if not content or not request_id or not parent_request_id or not decision_id or not report_id:
            return None
        if not isinstance(content, str) or not content:
            return None
        if str(binding.get("request_id") or "") != request_id or str(binding.get("parent_request_id") or "") != parent_request_id:
            return None
        if str(binding.get("decision_id") or "") != decision_id or str(binding.get("full_content") or "") != content:
            return None
        accepted, _reason = validate_formal_presentation_contract({
            "presentation_content": content,
            "decision_response": event.get("decision_response") or {},
        })
        if not accepted:
            return None
        expected_request = str(os.environ.get("EXPECTED_FORMAL_REQUEST_ID") or "").strip()
        if expected_request and expected_request not in {request_id, parent_request_id}:
            return None
        return {

            "key": f"report-delivery:ETF_FORMAL_DECISION:{decision_id}",
            "source_event_id": f"formal-bds:{source_path.name}",
            "event_type": "REPORT_DELIVERY_REQUEST",
            "notification_channel": "REPORT",
            "delivery_mode": "FULL_REPORT",
            "type": "正式报告",
            "title": "【ETF正式决策】",
            "content": content,
            "source": f"canonical-formal-bds:{source_path.name}",
            "report_type": "ETF_FORMAL_DECISION",
            "report_id": report_id,
            "request_id": request_id,
            "parent_request_id": parent_request_id,
            "task_id": str(event.get("task_id") or ""),
            "task_run_id": str(event.get("task_run_id") or decision_id),
            "occurrence_id": str(event.get("occurrence_id") or ""),
            "entry_mode": str(event.get("entry_mode") or ""),
            "source_identity": str(event.get("source") or ""),
            "related_decision_id": decision_id,
            "idempotency_key": f"ETF_FORMAL_DECISION:{decision_id}",
            "no_trade_authority": True,
            "content_hash": content_hash,
        }
    if str(event.get("event_type") or "") != "FORMAL_DECISION":
        return None
    binding = event.get("presentation_binding")
    if not isinstance(binding, dict):
        return None
    content = binding.get("full_content") or binding.get("content")
    request_id = str(binding.get("request_id") or event.get("parent_request_id") or "").strip()
    decision_id = str(binding.get("decision_id") or event.get("decision_id") or "").strip()
    report_id = str(binding.get("report_id") or event.get("report_id") or "").strip()
    content_hash = str(binding.get("content_hash") or binding.get("content_sha256") or "").strip()
    parent_request_id = str(event.get("parent_request_id") or binding.get("parent_request_id") or request_id).strip()
    task_run_id = str(event.get("task_run_id") or binding.get("task_run_id") or "").strip()
    occurrence_id = str(event.get("occurrence_id") or binding.get("occurrence_id") or "").strip()
    if not content or not request_id or not parent_request_id or not task_run_id or not occurrence_id or not content_hash or not decision_id or not report_id:
        return None
    if not isinstance(content, str) or not content:
        return None
    accepted, _reason = validate_formal_presentation_contract({
        "presentation_content": content,
        "decision_response": event.get("decision_response") or {},
    })
    if not accepted:
        return None
    expected_request = str(os.environ.get("EXPECTED_FORMAL_REQUEST_ID") or "").strip()
    if expected_request and expected_request != request_id:
        return None
    return {
        "key": f"report-delivery:ETF_FORMAL_DECISION:{report_id}",
        "source_event_id": f"formal-decision-completion:{source_path.name}",
        "event_type": "REPORT_DELIVERY_REQUEST",
        "notification_channel": "REPORT",
        "delivery_mode": "FULL_REPORT",
        "type": "正式报告",
        "title": str(binding.get("title") or "【ETF正式决策】"),
        "content": content,
        "source": f"canonical-formal-decision:{source_path.name}",
        "report_type": "ETF_FORMAL_DECISION",
        "report_id": report_id,
        "related_decision_id": decision_id,
        "parent_request_id": parent_request_id,
        "task_run_id": task_run_id,
        "occurrence_id": occurrence_id,
        "request_id": request_id,
        "content_hash": content_hash,
        "idempotency_key": f"ETF_FORMAL_DECISION:{report_id}",
        "no_trade_authority": True,
    }


def _notification_matches_intent(item: dict, match: dict) -> bool:
    """Require exact decision identity plus the notification's object/action identity."""
    intent = match.get("intent") or {}
    context = item.get("confirmation_context") or {}
    item_code = str(item.get("security_code") or context.get("security_code") or "")
    item_side = str(context.get("side") or "")
    item_lifecycle = str(context.get("lifecycle") or "")
    if item_code and str(intent.get("code") or "") != item_code:
        return False
    if item_side and str(intent.get("side") or "") != item_side:
        return False
    if item_lifecycle and str(intent.get("lifecycle") or "") != item_lifecycle:
        return False
    return True


def revalidate_pending_notifications(notifications: list[dict]) -> list[dict]:
    """Revalidate pending prompts against canonical facts using exact identity first."""
    reconciliation = read_json(STATE / "execution_reconciliation.json", {})
    matches = reconciliation.get("matches") or []
    for item in notifications:
        if str(item.get("lifecycle_status") or "").upper() != "WAITING_CONFIRMATION":
            continue
        event_type = str(item.get("event_type") or "")
        reason = ""
        if event_type == "PENDING_EXECUTION_CONFIRMATION":
            context = item.get("confirmation_context") or {}
            related_decision_id = str(item.get("related_decision_id") or context.get("decision_id") or "")
            exact = [match for match in matches if str((match.get("intent") or {}).get("decision_id") or "") == related_decision_id] if related_decision_id else []
            if related_decision_id:
                if len(exact) == 1 and _notification_matches_intent(item, exact[0]) and not bool(exact[0].get("requires_user_confirmation")):
                    reason = "exact related decision is canonically reconciled; confirmation is no longer required"
            else:
                code = str(item.get("security_code") or context.get("security_code") or "")
                side = str(context.get("side") or "")
                lifecycle = str(context.get("lifecycle") or "")
                date = str(context.get("suggested_execution_date") or context.get("execution_date") or "")
                candidates = [match for match in matches
                              if str((match.get("intent") or {}).get("code") or "") == code
                              and (not side or str((match.get("intent") or {}).get("side") or "") == side)
                              and (not lifecycle or str((match.get("intent") or {}).get("lifecycle") or "") == lifecycle)
                              and (not date or str(match.get("execution_date") or "") == date)]
                if len(candidates) == 1 and not bool(candidates[0].get("requires_user_confirmation")):
                    reason = "unique constrained legacy execution identity is reconciled"
        elif event_type == "收盘账户":
            source = str(item.get("source_event_id") or "")
            market_date = source.split(":", 1)[1] if source.startswith("close-account:") else ""
            closure = read_json(STATE / f"close_review_closure_{market_date}.json", {})
            if market_date and str(closure.get("status") or "").upper() == "CLOSED":
                reason = f"canonical close review closure completed for {market_date}"
        if reason:
            stamp = now().isoformat(timespec="seconds")
            item["lifecycle_status"] = "ARCHIVED"
            item["archived_at"] = item.get("archived_at") or stamp
            item["revalidation_reason"] = reason
    return notifications


CANONICAL_TEMPLATE_FAMILIES = {
    "PENDING_EXECUTION_CONFIRMATION": "成交确认",
    "ACCOUNT_FACT_CONFIRMATION": "账户确认",
    "E2E_RECOVERED": "判断恢复",
    "FORMAL_DECISION_PENDING": "决策提醒",
    "PULSE_FACT_UPDATE": "市场异动",
    "SYSTEM_EVENT": "系统阻塞",
    "CHANNEL_TEST": "测试",
    "收盘账户": "收盘账户",
    # Scheduled Trade Review is a bound full-report event. It must not be
    # treated as an unsupported/no-op notification family.
    "FORMAL_SCHEDULED_TRADE_REVIEW": "REPORT",
    "FORMAL_SCHEDULED_SYSTEM_REVIEW": "REPORT",
}
def canonical_template_family(event: dict) -> str | None:
    event_type = str(event.get("event_type") or event.get("type") or "")
    if event_type == "REPORT_DELIVERY_REQUEST":
        return "REPORT"
    if event_type == "FORMAL_DECISION_MATERIAL_CHANGE":
        ctx = event.get("confirmation_context") or {}
        status = str(ctx.get("opportunity_status") or "")
        previous = str(ctx.get("previous_opportunity_status") or "")
        if ctx.get("holding_action_changed"):
            return "持仓动作"
        if status in {"观察机会", "Trial机会", "Confirm机会"} and status != previous:
            return status
        if status == "无机会" and status != previous:
            return "机会失效"
        if ctx.get("risk_permission") != ctx.get("previous_risk_permission"):
            return "风险许可"
        return "观察机会" if status and status != "无机会" else "机会失效"
    family = CANONICAL_TEMPLATE_FAMILIES.get(event_type)
    if family is not None:
        return family
    binding = event.get("presentation_binding") or {}
    report_type = str(binding.get("report_type") or event.get("report_type") or "").strip().upper()
    task_id = str(binding.get("task_id") or event.get("task_id") or "").strip()
    if report_type in {"ETF_FORMAL_DECISION", "ETF_TRADE_REVIEW", "ETF_SYSTEM_REVIEW"} or task_id in {"ETF正式决策", "ETF交易复盘", "ETF系统复核"}:
        return "REPORT"
    return None
def _canonical_target(event: dict) -> str:
    ctx = event.get("confirmation_context") or {}
    name = str(event.get("security_name") or ctx.get("security_name") or "")
    code = str(event.get("security_code") or ctx.get("security_code") or "")
    return f"{name}（{code}）" if name and code else (name or code or "相关对象")
def _canonical_time(event: dict) -> str:
    ctx = event.get("confirmation_context") or {}
    value = ctx.get("account_event_time_beijing") or ctx.get("market_as_of_beijing") or ctx.get("decision_time_beijing")
    return human_time(value) if value else "未单独记录"
def _canonical_boundary(family: str) -> str:
    if family == "成交确认":
        return "仅确认既有成交及其归因，不生成新交易指令。"
    if family in {"观察机会", "Trial机会", "Confirm机会", "机会失效", "持仓动作", "风险许可"}:
        return "通知只转发已有正式判断；用户如需交易必须人工核对并下单，通知本身不代表成交。"
    if family in {"系统阻塞", "判断恢复"}:
        return "系统只报告当前恢复/阻塞边界，不修改MASTER、账户事实或交易权限。"
    if family == "决策提醒":
        return "提醒只表示需要运行正式判断，不代表正式决策已经完成，也不生成交易许可。"
    if family == "市场异动":
        return "仅转发可比市场事实变化，不代表正式决策、Trial、Confirm或成交。"
    if family == "账户确认":
        return "仅核对账户事实，不把价格波动或通知发送当作成交。"
    if family == "收盘账户":
        return "收盘提醒只请求账户事实确认，不生成交易指令。"
    return "这是通知通道测试，不代表真实行情、账户、交易或系统故障。"
def render_canonical_notification(event: dict) -> dict | None:
    # REPORT delivery is already a frozen canonical payload. The shared
    # interrupt renderer must not rewrite its title, body, or envelope.
    if str(event.get("event_type") or "") == "REPORT_DELIVERY_REQUEST":
        return event
    # PULSE_FACT_UPDATE already carries the producer-owned short user body.
    # Keep it out of the legacy market-event renderer so old audit sections
    # cannot be appended after the final body.
    if str(event.get("event_type") or "") == "PULSE_FACT_UPDATE":
        return event
    family = canonical_template_family(event)
    if family is None:
        return None
    if family == "REPORT":
        rendered = dict(event)
        binding = event.get("presentation_binding") or {}
        full_content = str(binding.get("full_content") or event.get("content") or "")
        if not full_content:
            completion_path = os.environ.get("SCHEDULED_REVIEW_COMPLETION_PATH", "").strip()
            if completion_path:
                candidate = Path(completion_path)
                candidate = candidate if candidate.is_absolute() else ROOT / completion_path
                completion = read_json(candidate, {})
                completion_binding = completion.get("presentation_binding") or {}
                full_content = str(completion_binding.get("full_content") or "")
        first_line = full_content.splitlines()[0].strip() if full_content.splitlines() else ""
        rendered["title"] = first_line or event.get("title") or "ETF正式复盘"
        rendered["content"] = full_content
        rendered["user_action"] = event.get("user_action") or "无需交易操作；如需交易，必须由用户人工确认和执行。"
        rendered["template_family"] = "REPORT"
        return rendered
    rendered = dict(event)
    rendered["template_family"] = family
    target = _canonical_target(event)
    ctx = event.get("confirmation_context") or {}
    capital_route_section = f"### 资本去向\n{ctx.get('capital_route')}\n\n" if ctx.get("capital_route") else ""
    if family == "成交确认":
        title = f"【成交确认】{target}"
        body = (
            f"### 发生了什么\n{target}已有成交事实。\n\n"
            f"### 成交事实与缺口\n{event.get('content') or '成交归因信息尚未完整。'}\n\n"
            f"### 你需要做什么\n{event.get('user_action') or '确认既有成交归因'}\n\n"
            f"> {_canonical_boundary(family)}\n\n### 事实时点（北京时间）\n{_canonical_time(event)}"
        )
    elif family == "账户确认":
        title = "【账户确认】发现未解释的持仓/资金变化"
        body = (
            f"### 发生了什么\n{event.get('content') or '发现未解释的账户事实变化。'}\n\n"
            f"### 你需要做什么\n{event.get('user_action') or '确认是否存在实际成交或资金划转。'}\n\n"
            f"> {_canonical_boundary(family)}\n\n### 事实时点（北京时间）\n{_canonical_time(event)}"
        )
    elif family == "收盘账户":
        title = "【收盘账户】请确认15:00后的账户事实"
        body = f"### 发生了什么\n当前交易日收盘账户事实仍需确认。\n\n### 你需要做什么\n请上传15:00收盘后的券商持仓/账户截图，或确认收盘账户无变化。\n\n> {_canonical_boundary(family)}"
    elif family == "系统阻塞":
        title = "【系统阻塞】ETF系统当前存在影响判断的运行阻塞"
        body = f"### 发生了什么\n{event.get('content') or '系统运行状态未达到可依赖条件。'}\n\n### 你需要做什么\n暂缓依据系统执行新的交易判断，等待系统恢复。\n\n> {_canonical_boundary(family)}"
    elif family == "判断恢复":
        title = "【判断恢复】此前暂缓的正式判断可以继续"
        body = f"### 发生了什么\n{event.get('content') or '此前暂缓的正式判断所需信息已经恢复。'}\n\n### 当前边界\n系统可以继续正式判断，但不生成新的交易指令。\n\n> {_canonical_boundary(family)}"
    elif family == "决策提醒":
        title = "【决策提醒】建议运行【ETF正式决策】"
        ctx = event.get("confirmation_context") or {}
        evidence_time = human_time(ctx.get("evidence_time_beijing")) if ctx.get("evidence_time_beijing") else "未单独记录"
        positions = "；".join(str(item) for item in (ctx.get("positions") or []) if item) or "当前持仓明细未提供。"
        object_text = str(ctx.get("applicable_object") or "").strip() or "触发对象未单独登记。"
        body = (
            f"### 发生了什么\n固定脉冲识别为：{ctx.get('trigger_reason') or '市场、风险或账户事实发生变化'}。\n\n"
            f"{event.get('content') or '市场、风险或持仓状态发生了需要复核的变化。'}\n\n"
            f"涉及对象：{object_text}\n\n"
            f"### 当前事实\n{ctx.get('market_snapshot') or '市场事实未提供。'}\n"
            f"{ctx.get('overseas_snapshot') or '海外事实未提供。'}\n"
            f"{ctx.get('account_snapshot') or '账户事实未提供。'}\n"
            f"当前实际持仓：{positions}\n\n"
            f"### 为什么需要重新判断\n{ctx.get('risk_snapshot') or '当前风险和资本比较事实不完整。'}\n"
            "上述事实说明需要重新进入正式判断，但不提前替代正式判断中的Discovery、观察ETF、机会ETF、Trial、Confirm和持仓动作评估。\n\n"
            "### 你现在可以做什么\n建议立即运行【ETF正式决策】。如果暂不运行，系统将在下一自动正式决策节点重新读取最新合法事实并完成判断。\n\n"
            "### 当前边界\n本提醒不是正式决策正文，不代表已经形成新的买入、卖出、Trial、Confirm或持仓动作结论。系统不会自动下单或调仓。\n\n"
            f"> {_canonical_boundary(family)}\n\n### 触发事实时点（北京时间）\n{evidence_time}"
        )
    elif family == "市场异动":
        title = str(event.get("title") or "【市场异动】既有监测对象出现可比事实变化")
        evidence_time = human_time(ctx.get("evidence_time_beijing")) if ctx.get("evidence_time_beijing") else "未单独记录"
        body = (
            f"### 发生了什么\n{event.get('content') or '既有监测对象出现可比事实变化。'}\n\n"
            f"涉及对象：{ctx.get('applicable_object') or '相关监测对象'}\n\n"
            f"### 变化前后\n{ctx.get('before_fact') or '变化前事实未提供。'}\n{ctx.get('after_fact') or '变化后事实未提供。'}\n\n"
            f"### 你需要做什么\n{event.get('user_action') or '无需立即交易；在正式判断中重新核对。'}\n\n"
            f"### 当前边界\n{_canonical_boundary(family)}\n\n"
            f"### 事实时点（北京时间）\n{evidence_time}"
        )
    elif family == "风险许可":
        previous_risk = str(ctx.get("previous_risk_permission") or "未记录")
        risk = str(ctx.get("risk_permission") or "未记录")
        title = f"【风险许可】{previous_risk} → {risk}"
        change_summary = "\n".join(str(x) for x in (ctx.get("change_summary") or []) if x) or f"风险许可：{previous_risk} → {risk}"
        body = (
            f"### 发生了什么\n{change_summary}\n\n"
            f"### 当前风险许可\n{previous_risk} → {risk}\n\n"
            f"### 为什么现在值得关注\n{ctx.get('decisive_reason') or '正式风险许可发生了实质变化。'}\n\n"
            f"### 当前正式动作\n{ctx.get('current_action') or '当前正式决策未要求新的交易动作。'}\n\n"
            f"{capital_route_section}"
            f"### 你需要做什么\n{event.get('user_action') or '无明确交易动作时无需下单。'}\n\n"
            f"### 下一关注点\n{ctx.get('next_validation') or '在下一正式复核节点重新判断。'}\n\n"
            f"> {_canonical_boundary(family)}\n\n### 事实时点（北京时间）\n{_canonical_time(event)}"
        )
    elif family in {"观察机会", "Trial机会", "Confirm机会", "机会失效", "持仓动作"}:
        status = str(ctx.get("opportunity_status") or family)
        previous = str(ctx.get("previous_opportunity_status") or "")
        risk = str(ctx.get("risk_permission") or "")
        title = f"【{family}】{target}"
        change_summary = "\n".join(str(x) for x in (ctx.get("change_summary") or []) if x)
        body = (
            f"### 发生了什么\n{change_summary or f'{target}的正式判断发生变化。'}\n\n"
            f"### 当前正式状态\n{previous + ' → ' if previous and previous != status else ''}{status}"
            f"{f'；风险许可：{risk}' if risk else ''}\n\n"
            f"### 为什么现在值得关注\n{ctx.get('decisive_reason') or '正式决策形成了实质变化。'}\n\n"
            f"### 当前正式动作\n{ctx.get('current_action') or '当前正式决策未要求新的交易动作。'}\n\n"
            f"{capital_route_section}"
            f"### 你需要做什么\n{event.get('user_action') or '无明确交易动作时无需下单。'}\n\n"
            f"### 下一关注点\n{ctx.get('next_validation') or '在下一正式复核节点重新判断。'}\n\n"
            f"> {_canonical_boundary(family)}\n\n### 事实时点（北京时间）\n{_canonical_time(event)}"
        )
    elif family == "测试":
        title = "【测试】ETF系统通知中心"
        body = str(event.get("content") or "通知通道测试。")
    else:
        return None
    rendered["title"] = title
    rendered["content"] = body
    rendered["type"] = family
    return rendered

def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--mode", choices=["event", "close", "close-test", "channel-test"], default="event"); parser.add_argument("--formal-content-file", default=""); args = parser.parse_args()
    token = os.environ.get("PUSHPLUS_TOKEN", "").strip(); state_path = STATE / "notification_center.json"; state = read_json(state_path, {"schema_version": "1.0", "recent": []})
    formal_event = None
    if args.formal_content_file:
        source_path = Path(args.formal_content_file)
        if not source_path.is_file():
            print(json.dumps({"status": "FAILED", "error": "formal content file missing"}, ensure_ascii=False))
            return 1
        formal_event = formal_content_event(source_path)
        if formal_event is None:
            print(json.dumps({"status": "FAILED", "error": "formal presentation_content missing"}, ensure_ascii=False))
            return 1
    raw_items = list(state.get("notifications") or [])
    if not raw_items: raw_items = [normalize_notification(x, x) for x in (state.get("recent") or [])]
    notifications = expire_notifications(raw_items)
    notifications = revalidate_pending_notifications(notifications)
    if formal_event is not None:
        event = formal_event
    elif args.mode == "channel-test":
        event = {"key": f"channel-test:{now().isoformat(timespec='seconds')}", "type": "测试", "title": "【测试】ETF系统通知中心", "content": "这是一条通知通道测试，不代表真实行情、账户、交易或系统故障。\n\n你现在需要做什么：无需操作。收到即表示 GitHub → PushPlus → 微信通道正常。", "source": "manual_test", "event_type": "CHANNEL_TEST", "user_severity": "测试", "user_action": "无需操作"}
    else:
        validation_error = report_delivery_validation_error()
        if validation_error:
            stamp = now().isoformat(timespec="seconds")
            state.update({
                "schema_version": "2.2",
                "updated_at": stamp,
                "last_status": "FAILED",
                "last_type": "REPORT_DELIVERY_REQUEST",
                "last_error": validation_error,
                "notifications": notifications[-HISTORY_LIMIT:],
                "recent": [compact_recent(x) for x in notifications[-HISTORY_LIMIT:]],
                "pending_questions": [x["notification_id"] for x in notifications if x.get("lifecycle_status") == "WAITING_CONFIRMATION"],
            })
            write_json(state_path, state)
            print(json.dumps({"status": "FAILED", "event_type": "REPORT_DELIVERY_REQUEST",
                              "error": validation_error}, ensure_ascii=False))
            return 1
        event = choose_event(args.mode)
    if event:
        event = render_canonical_notification(event)
        if event is None:
            print(json.dumps({"status": "UNSUPPORTED_EVENT_TYPE", "event_type": "unknown"}, ensure_ascii=False))
            return 2
    if not event:
        state.update({"schema_version": "2.2", "updated_at": now().isoformat(timespec="seconds"), "notifications": notifications, "recent": [compact_recent(x) for x in notifications[-HISTORY_LIMIT:]], "pending_questions": [x["notification_id"] for x in notifications if x.get("lifecycle_status") == "WAITING_CONFIRMATION"]}); write_json(state_path, state); print(json.dumps({"status": "NO_NOTIFICATION_NEEDED"}, ensure_ascii=False)); return 0
    existing = find_existing_notification(notifications, event)
    force_resend = os.environ.get("FORCE_NOTIFICATION_RESEND", "").strip().lower() == "true"
    managed_statuses = {"SENT", "WAITING_CONFIRMATION", "CONFIRMED", "ARCHIVED", "DELIVERY_UNKNOWN", "CLAIMED"}
    if str((event or {}).get("source_event_id") or "").startswith(("direct-formal-decision:", "direct-scheduled-review:")):
        managed_statuses.add("EXPIRED")  # Expiry is not permission to resend a frozen report.
    if existing and existing.get("lifecycle_status") in managed_statuses and not force_resend:
        state.update({"schema_version": "2.2", "updated_at": now().isoformat(timespec="seconds"), "notifications": notifications, "recent": [compact_recent(x) for x in notifications[-HISTORY_LIMIT:]], "pending_questions": [x["notification_id"] for x in notifications if x.get("lifecycle_status") == "WAITING_CONFIRMATION"]}); write_json(state_path, state); print(json.dumps({"status": "ALREADY_MANAGED", "notification_id": existing.get("notification_id"), "lifecycle_status": existing.get("lifecycle_status")}, ensure_ascii=False)); return 0
    if force_resend:
        # Explicit manual recovery may resend the exact bound event once. It does
        # not create a new completion, report, event, or notification identity.
        existing = None
    if existing and existing.get("lifecycle_status") == "EXPIRED":
        # EXPIRED is historical delivery state, not an active idempotency barrier.
        # The current request-bound event has passed identity,正文 and hash
        # validation above, so create a fresh notification for this event.
        existing = None
    item = normalize_notification(event, existing)
    # Preserve the complete identity of a Scheduled Review REPORT in the
    # durable notification record. The verifier binds delivery to this exact
    # report/run/request; losing these fields makes a successful provider call
    # look like an unrelated pulse notification.
    if str(event.get("event_type") or "") == "REPORT_DELIVERY_REQUEST":
        for key in ("report_type", "report_id", "request_id", "parent_request_id", "task_id", "task_run_id", "occurrence_id", "idempotency_key", "content_hash"):
            if event.get(key) not in (None, ""):
                item[key] = event.get(key)
        if isinstance(event.get("presentation_binding"), dict):
            item["presentation_binding"] = dict(event["presentation_binding"])
    item["lifecycle_status"] = "CREATED"; item["created_at"] = item.get("created_at") or now().isoformat(timespec="seconds")
    if not token:
        stamp = now().isoformat(timespec="seconds")
        item["last_attempted_at"] = stamp
        item["response"] = {"error": "PUSHPLUS_TOKEN missing"}
        item["lifecycle_status"] = "FAILED"
        notifications = [x for x in notifications if x.get("notification_id") != item["notification_id"]]
        notifications.append(item)
        state.update({"schema_version": "2.2", "updated_at": stamp, "last_status": "FAILED", "last_type": item["event_type"], "last_title": item["title"], "notifications": notifications[-HISTORY_LIMIT:], "recent": [compact_recent(x) for x in notifications[-HISTORY_LIMIT:]], "pending_questions": [x["notification_id"] for x in notifications if x.get("lifecycle_status") == "WAITING_CONFIRMATION"]}); write_json(state_path, state); print(json.dumps({"status": "FAILED", "notification_id": item["notification_id"], "lifecycle_status": "FAILED"}, ensure_ascii=False)); return 1
    # Formal Decision is contractually plain text. Keep the established Markdown
    # path for system review, trade review, and other existing notification families.
    # Plain text preserves standalone section headings and blank lines for all
    # canonical frozen reports. Markdown rendering may collapse a heading and
    # its first paragraph in the PushPlus client; the frozen body is unchanged.
    pushplus_template = "txt" if item["event_type"] in {"FORMAL_DECISION", "REPORT_DELIVERY_REQUEST"} else "markdown"
    item["pushplus_template"] = pushplus_template
    claimed, claim_response = claim_provider_delivery(item)
    item["provider_claim"] = claim_response
    if not claimed:
        if claim_response.get("claim") == "already_claimed":
            print(json.dumps({"status": "ALREADY_CLAIMED", "idempotency_key": item.get("idempotency_key")}, ensure_ascii=False))
            return 0
        item["lifecycle_status"] = "FAILED"
        item["response"] = claim_response
        print(json.dumps({"status": "FAILED", "error": "provider_claim_failed", "details": claim_response}, ensure_ascii=False))
        return 1
    ok, response = send(token, item["title"], item["content"], template=pushplus_template); stamp = now().isoformat(timespec="seconds"); item["last_attempted_at"] = stamp; item["response"] = response
    try:
        provider_code = int(response.get("pushplus_code"))
    except (TypeError, ValueError):
        provider_code = 0
    explicit_provider_failure = response.get("http_status") == 200 and provider_code > 0 and provider_code != 200
    failed_status = ("DELIVERY_UNKNOWN" if item["event_type"] == "REPORT_DELIVERY_REQUEST"
                      and not explicit_provider_failure else "FAILED")
    item["lifecycle_status"] = "WAITING_CONFIRMATION" if ok and item["event_type"] in {"PENDING_EXECUTION_CONFIRMATION", "成交确认", "账户确认", "ACCOUNT_FACT_CONFIRMATION", "收盘账户"} else ("SENT" if ok else failed_status); item["sent_at"] = stamp if ok else item.get("sent_at")
    if existing: notifications = [x for x in notifications if x.get("notification_id") != item["notification_id"]]
    notifications.append(item)
    state = {"schema_version": "2.2", "updated_at": stamp, "last_status": item["lifecycle_status"], "last_type": item["event_type"], "last_title": item["title"], "notifications": notifications[-HISTORY_LIMIT:], "recent": [compact_recent(x) for x in notifications[-HISTORY_LIMIT:]], "pending_questions": [x["notification_id"] for x in notifications if x.get("lifecycle_status") == "WAITING_CONFIRMATION"], "policy": "只推送会改变用户关注、风险许可、机会状态、持仓动作、执行确认或系统可靠性的实质事件；总资产/市值/浮动盈亏等纯盯市变化不作为账户异常；同一实质账户事件和同一正式decision_id不得重复推送；收盘账户提醒仅在A股交易日触发。", "safety_boundary": "通知中心只转发已有正式判断，不生成交易动作，不修改MASTER、风险许可、金额或卖出份额；正式成交只能由用户确认入口提交。"}
    write_json(state_path, state); print(json.dumps(item, ensure_ascii=False)); return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
