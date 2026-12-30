from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, median
from datetime import datetime, timezone

try:
    from research_decision_outcome import canonical_records, execution_index, object_judgments, MarketEvidence, aggregate, HORIZONS
except ModuleNotFoundError:
    from scripts.research_decision_outcome import canonical_records, execution_index, object_judgments, MarketEvidence, aggregate, HORIZONS

try:
    from state_manager import atomic_json_write
except ModuleNotFoundError:
    from scripts.state_manager import atomic_json_write

try:
    from decision_trade_link import resolve_link, _time
except ModuleNotFoundError:
    from scripts.decision_trade_link import resolve_link, _time

try:
    from build_post_market_review import build_close_data_contract
except ModuleNotFoundError:
    from scripts.build_post_market_review import build_close_data_contract


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _safe_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _pct(new, old):
    n, o = _safe_float(new), _safe_float(old)
    if n is None or o in (None, 0.0):
        return None
    return round((n / o - 1.0) * 100.0, 4)


def _normalize_used(raw, decision_time=None) -> tuple[str, list[dict], list[str]]:
    warnings: list[str] = []
    if raw is None:
        return "NOT_RECORDED", [], warnings
    if raw == []:
        return "EXPLICIT_NONE", [], warnings
    if not isinstance(raw, list):
        return "INVALID", [], ["research_evidence_used must be a list"]
    rows: list[dict] = []
    if len(raw) > 3:
        warnings.append("research_evidence_used exceeds max 3; audit keeps first 3 only")
    for item in raw[:3]:
        if not isinstance(item, dict):
            warnings.append("non-object research attribution ignored")
            continue
        evidence_id = str(item.get("evidence_id") or item.get("evidence") or "").strip()
        change = str(item.get("change") or item.get("evidence_change") or "").strip()
        effect = str(item.get("decision_effect") or item.get("effect") or "").strip()
        if not evidence_id or not effect:
            warnings.append("research attribution missing evidence_id or decision_effect")
            continue
        stamp = item.get("evidence_as_of_beijing")
        evidence_time, cutoff = _time(stamp), _time(decision_time)
        if stamp and (not evidence_time or (cutoff and evidence_time > cutoff)):
            warnings.append("research evidence time invalid or after decision cutoff")
            continue
        code = str(item.get("security_code") or item.get("code") or "").strip()
        if code and not re.fullmatch(r"\d{6}", code):
            warnings.append("research attribution security code invalid")
            continue
        row = {"evidence_id": evidence_id, "change": change, "decision_effect": effect}
        if code:
            row["security_code"] = code
        if stamp:
            row["evidence_as_of_beijing"] = stamp
        # Explicit object-specific attribution is retained in its owner below;
        # legacy evidence summary remains compatible.
        rows.append(row)
    return ("EXPLICIT" if rows else "INVALID"), rows, warnings


def _daily_history(root: Path) -> tuple[list[str], dict[str, dict]]:
    by_date: dict[str, dict] = {}
    base = root / "events/research/daily_features"
    for path in sorted(base.glob("*.json")) if base.exists() else []:
        obj = _load(path)
        date = str(obj.get("market_date") or "")
        if date:
            by_date[date] = obj
    return sorted(by_date), by_date


def _name_map(root: Path) -> dict[str, str]:
    cfg = _load(root / "config/market/etf_monitor_universe.json")
    return {str(x.get("code")): str(x.get("name")) for x in (cfg.get("objects") or []) if x.get("code")}


def _infer_action_object(event: dict, names: dict[str, str]) -> tuple[str, str, str]:
    formal = event.get("formal_decision") or {}
    amount = str(formal.get("amount_action") or "")
    main = str(formal.get("main_candidate") or "")
    explicit = str(event.get("candidate_code") or formal.get("candidate_code") or formal.get("code") or "")
    codes = re.findall(r"(?<!\d)(\d{6})(?!\d)", amount)
    code = explicit or (codes[0] if len(set(codes)) == 1 else "")
    if not code:
        main_codes = re.findall(r"(?<!\d)(\d{6})(?!\d)", main)
        code = main_codes[0] if len(set(main_codes)) == 1 else ""
    text = amount
    if code and code in amount:
        segments = re.split(r"[；;。]", amount)
        matched = [x for x in segments if code in x]
        if matched:
            text = matched[0]
    if any(k in text for k in ("卖出", "退出", "降低风险", "减持", "释放")):
        action = "SELL"
    elif any(k in text for k in ("买入", "Trial", "Confirm", "新增")) and "新增0元" not in text:
        action = "BUY"
    elif code:
        action = "OBSERVE_OR_HOLD"
    else:
        action = "NO_PRIMARY_OBJECT"
    name = str(event.get("candidate_name") or names.get(code) or "")
    return code, name, action


def _start_prices(event: dict) -> dict[str, float]:
    prices: dict[str, float] = {}
    for row in ((event.get("comparison_snapshot") or {}).get("items") or []):
        code = str(row.get("code") or "")
        price = _safe_float(row.get("price"))
        if code and price not in (None, 0.0):
            prices[code] = price
    code = str(event.get("candidate_code") or "")
    p = _safe_float(event.get("price_at_decision"))
    if code and p not in (None, 0.0):
        prices[code] = p
    return prices


def _future_row(daily: dict, code: str) -> dict:
    return next((x for x in (daily.get("features") or []) if str(x.get("code") or "") == code), {})

VERIFIED_CLOSE_STATUSES = {"VERIFIED_SESSION_CLOSE"}


def _completed_session_close_status(root: Path, daily: dict) -> tuple[bool, str, dict]:
    source_snapshot = str(daily.get("source_snapshot") or "")
    market_date = str(daily.get("market_date") or "")
    if source_snapshot:
        snapshot_path = root / source_snapshot
        if not snapshot_path.exists():
            return False, "SOURCE_SNAPSHOT_MISSING", {}
        snapshot = _load(snapshot_path)
        current = {
            "market_date": market_date,
            "latest_valid_node": snapshot.get("node") or "",
            "latest_snapshot": source_snapshot,
        }
        contract = build_close_data_contract(root, current)
        if contract.get("verified_session_close") is True and str(contract.get("status") or "").upper() in VERIFIED_CLOSE_STATUSES:
            return True, "VERIFIED_SESSION_CLOSE", contract
        return False, f"UNVERIFIED_SESSION_CLOSE:{contract.get('status') or 'MISSING'}", contract

    return False, "MISSING_SOURCE_SNAPSHOT", {}



def _build_outcome(root: Path, event: dict, names: dict[str, str], dates: list[str], by_date: dict[str, dict], used: list[dict], linked_override=None) -> dict:
    decision_id = str(event.get("decision_id") or "")
    decision_date = str(event.get("market_date") or "")
    code, name, action = _infer_action_object(event, names)
    starts = _start_prices(event)
    price0 = starts.get(code)
    later_dates = [d for d in dates if d > decision_date]
    horizons: dict[str, dict] = {}
    direction = 1.0 if action == "BUY" else (-1.0 if action == "SELL" else 0.0)
    for h in (1, 3, 5):
        key = f"T_plus_{h}"
        if len(later_dates) < h:
            horizons[key] = {"status": "PENDING", "target_trading_day_index": h}
            continue
        qualified_dates: list[tuple[str, dict, str, dict]] = []
        blocked_dates: list[dict] = []
        for future_date in later_dates:
            future_daily = by_date[future_date]
            ok, reason, contract = _completed_session_close_status(root, future_daily)
            if ok:
                qualified_dates.append((future_date, future_daily, reason, contract))
            else:
                blocked_dates.append({
                    "market_date": future_date,
                    "reason": reason,
                    "market_phase": future_daily.get("market_phase"),
                    "source_snapshot": future_daily.get("source_snapshot"),
                })
        if len(qualified_dates) < h:
            horizons[key] = {
                "status": "PENDING",
                "target_trading_day_index": h,
                "maturity_blocked_by": "QUALIFIED_CLOSE_SEQUENCE_INCOMPLETE",
                "blocked_dates": blocked_dates[:5],
            }
            continue
        date, daily, close_reason, close_contract = qualified_dates[h - 1]
        row = _future_row(daily, code) if code else {}
        candidate_return = _pct(row.get("close"), price0) if row and price0 not in (None, 0.0) else None
        peer_returns = []
        for peer_code, start in starts.items():
            peer = _future_row(daily, peer_code)
            r = _pct(peer.get("close"), start) if peer else None
            if r is not None:
                peer_returns.append(r)
        peer_median = round(median(peer_returns), 4) if peer_returns else None
        relative = round(candidate_return - peer_median, 4) if candidate_return is not None and peer_median is not None else None
        signed = round(direction * candidate_return, 4) if direction and candidate_return is not None else None
        signed_relative = round(direction * relative, 4) if direction and relative is not None else None
        status = "MATURED" if candidate_return is not None else "DATA_MISSING"
        horizons[key] = {
            "status": status,
            "market_date": date,
            "close_qualification": close_reason,
            "close_data_contract": close_contract,
            "candidate_close_return_pct": candidate_return,
            "etf_universe_median_return_pct": peer_median,
            "relative_to_etf_universe_median_pct_points": relative,
            "decision_direction_adjusted_return_pct": signed,
            "decision_direction_adjusted_relative_pct_points": signed_relative,
            "interpretation": "BUY后上涨为正；SELL后继续下跌为正。相对值用于避免把全市场共同涨跌误记为研究贡献。" if direction else "观察/持有类决策不计算方向调整收益。",
        }
    linked_trades = linked_override
    if linked_trades is None:
        linked_trades = []
        trade_dir = root / "events/trades"
        for path in sorted(trade_dir.glob("*.json")) if trade_dir.exists() else []:
            trade = _load(path)
            resolved_id, _, link_status = resolve_link(root, trade, str(trade.get("linked_decision_id") or ""))
            if resolved_id == decision_id:
                linked_trades.append({
                    "event_id": trade.get("event_id") or path.stem,
                    "confirmed_at_beijing": trade.get("confirmed_at_beijing"),
                    "side": trade.get("side"),
                    "quantity": trade.get("quantity"),
                    "price": trade.get("price"),
                    "pit_link_status": link_status,
                })
    return {
        "schema_version": "2.0",
        "decision_id": decision_id,
        "market_date": decision_date,
        "candidate_code": code,
        "candidate_name": name,
        "display_name": f"{name}（{code}）" if name and code else "",
        "action_class": action,
        "price_at_decision": price0,
        "research_evidence_used": used,
        "horizons": horizons,
        "linked_trades": linked_trades,
        "read_only": True,
        "method_note": "严格使用决策日之后已经形成且具备completed-session close资格的交易日日线事实；T+1/T+3/T+5未到或仅有CONTINUOUS/auction/live/partial事实时保持PENDING，不用未来信息补值。ETF全集相对结果使用决策时点comparison_snapshot中的各ETF价格作为统一起点。",
        "decision_boundary": "结果只用于判断质量、执行质量和研究贡献复盘；不自动修改MASTER、不生成交易动作、不把相关性解释为因果。",
    }


def build(root: Path, as_of_market_date: str | None = None) -> dict:
    outcome_dir = root / "events/research/decision_outcomes"
    outcome_dir.mkdir(parents=True, exist_ok=True)
    names = _name_map(root)
    dates, by_date = _daily_history(root)
    records, aliases, conflicts = canonical_records(root)
    linked_by_decision, all_trades = execution_index(root, aliases)
    current = _load(root / "data/state/CURRENT.json")
    as_of = as_of_market_date or str(current.get("market_date") or "") or max(dates, default="")
    market = MarketEvidence(root, as_of)
    decisions = {}
    module_counts = Counter()
    decision_status_counts = Counter()
    warnings = []
    evidence_samples = defaultdict(lambda: defaultdict(list))
    mature_explicit_decisions = 0
    outcomes = []
    latest_today = []
    for record in records:
        decision_id = record["decision_id"]
        if as_of and record["market_date"] > as_of:
            continue
        e = record["event"]
        formal = e.get("formal_decision") or {}
        raw = e.get("research_evidence_used")
        if raw is None:
            raw = formal.get("research_evidence_used")
        if raw is None and isinstance(e.get("decision_response"),dict):
            raw=e["decision_response"].get("research_evidence_used")
        if raw is None:
            summary = e.get("fact_summary")
            raw = summary.get("research_evidence_used") if isinstance(summary,dict) else None
        status, used, row_warnings = _normalize_used(raw, record["decision_time_beijing"])
        decision_status_counts[status] += 1
        for row in used:
            module_counts[row["evidence_id"]] += 1
        if row_warnings:
            warnings.append({"decision_id": decision_id, "warnings": row_warnings})
        linked = [{**x,"execution_price_outcomes":market.execution_outcomes(x)} for x in linked_by_decision.get(decision_id, [])]
        if not market.calendar and record["source_type"] == "STRUCTURED_EVENT":
            # Backward-compatible isolated/legacy fixture without calendar.
            # Production always supplies current exchange calendar.
            outcome = _build_outcome(root, e, names, dates, by_date, used, linked_override=linked)
        else:
            objects = market.outcomes(record, object_judgments(record, linked))
            # Never invent one candidate for a multi-object judgment.
            # Top-level horizons are coverage counts, not synthetic returns.
            code, name, act = _infer_action_object(e, names)
            primary = next((x for x in objects if x["code"] == code), None) if code else None
            horizons = {}
            for h in HORIZONS:
                key = f"T_plus_{h}"
                counts = Counter(x["horizons"][key]["status"] for x in objects)
                if primary and len(objects)==1:
                    horizons[key] = dict(primary["horizons"][key])
                else:
                    horizons[key] = {"status": "MATURED" if counts.get("MATURED") else "PENDING" if counts.get("PENDING") else "DATA_MISSING",
                                     "object_status_counts": dict(counts), "object_count": len(objects),
                                     "method": "coverage only; see object_outcomes for individual price outcomes"}
            outcome = {"schema_version":"2.0","decision_id":decision_id,
                "market_date":record["market_date"],"referred_market_date":e.get("market_date"),
                "decision_time_beijing":record["decision_time_beijing"],"source_type":record["source_type"],
                "source_path":record["source_path"],"source_content_hash":record["content_hash"],
                "body_status":"AVAILABLE" if record["content"] else "BODY_NOT_AVAILABLE",
                "identity_conflict":bool(record.get("identity_conflict")),"repeated_body_identity_count":record.get("repeated_body_identity_count",1),"candidate_code":code,"candidate_name":name,
                "action_class":act if code else "MULTI_OBJECT_OR_NO_PRIMARY_OBJECT",
                "research_evidence_used":used,"research_attribution_status":status,
                "linked_trades":linked,"horizons":horizons,"object_outcomes":objects,"read_only":True,
                "method_note":"T+1/3/5/10 use exact exchange trading dates; reference prices are not actual executions or proof of task consumption.",
                "decision_boundary":"只用于研究、复盘及经验维护；不生成交易动作，不修改MASTER。"}
        outcome.update({"source_path":record["source_path"],"source_type":record["source_type"],
                        "decision_time_beijing":record["decision_time_beijing"]})
        # File identity uses a platform-safe prefix; canonical decision ID is
        # retained within the existing outcome store and never rewritten.
        file_id = decision_id.replace("FORMAL_COMPLETION:", "formal-completion-").replace(":", "_")
        if not re.fullmatch(r"[A-Za-z0-9_.+-]+", file_id):
            import hashlib
            file_id = "formal-decision-" + hashlib.sha256(decision_id.encode()).hexdigest()
        output = outcome_dir / (file_id + ".json")
        existing = _load(output)
        if existing and existing.get("decision_id") != decision_id:
            warnings.append({"decision_id":decision_id,"warnings":["outcome identity conflict"]});continue
        if existing != outcome:
            atomic_json_write(output, outcome)
        outcomes.append(outcome)
        if record["market_date"]==as_of:
            today_objects = outcome.get("object_outcomes") or []
            latest_today.append({"decision_id":decision_id,"decision_time_beijing":record["decision_time_beijing"],
                "source_path":record["source_path"],"research_attribution_status":status,
                "object_count":len(today_objects),"object_action_counts":dict(Counter(o["action_class"] for o in today_objects)),
                "linked_trade_ids":[x["event_id"] for x in linked]})
        matured = [v for v in outcome.get("horizons",{}).values() if v.get("status") == "MATURED"]
        if status == "EXPLICIT" and matured:
            mature_explicit_decisions += 1
            # Score only an explicitly attributed *single* object with a
            # verified directional result; never assign multi-object results
            # to an evidence ID merely because the same run mentioned it.
            if market.calendar:
                for item in used:
                    if not isinstance(item,dict):continue
                    eid=str(item.get("evidence_id") or item.get("evidence") or "")
                    code=str(item.get("security_code") or item.get("code") or "")
                    obj=next((x for x in outcome.get("object_outcomes",[]) if x["code"]==code),None)
                    if not eid or not obj:continue
                    for h,row in obj.get("horizons",{}).items():
                        if row.get("status")!="MATURED":continue
                        val=_safe_float(row.get("direction_adjusted_cash_comparison_pct"))
                        if val is not None:evidence_samples[eid][h+"_absolute"].append(val)
            if record["source_type"]=="STRUCTURED_EVENT" and not market.calendar:
                for evidence in used:
                    for h,row in outcome.get("horizons",{}).items():
                        if row.get("status")!="MATURED":continue
                        for k,field in (("absolute","decision_direction_adjusted_return_pct"),("relative","decision_direction_adjusted_relative_pct_points")):
                            val=_safe_float(row.get(field))
                            if val is not None:evidence_samples[evidence["evidence_id"]][h+"_"+k].append(val)
        decisions[decision_id]={"attribution_status":status,"research_evidence_used":used}
    effectiveness = {eid:{k:{"sample_count":len(vals),"mean_direction_adjusted_value":round(mean(vals),4),
                            "positive_count":sum(v>0 for v in vals),"negative_count":sum(v<0 for v in vals)}
                          for k,vals in buckets.items()} for eid,buckets in evidence_samples.items()}
    trade_rows = []
    for trade in all_trades:
        d=decisions.get(trade["linked_decision_id"]) or {}
        trade_rows.append({**trade,"display_name":f"{trade.get('name','')}（{trade.get('code','')}）",
                           "research_attribution_status":d.get("attribution_status","NO_LINKED_ATTRIBUTION"),
                           "research_evidence_used":d.get("research_evidence_used",[])})
    trade_rows.sort(key=lambda x:str(x.get("executed_at_beijing") or x.get("confirmed_at_beijing") or ""),reverse=True)
    trade_counts=Counter(x["research_attribution_status"] for x in trade_rows)
    total=sum(decision_status_counts.values())
    explicit=decision_status_counts.get("EXPLICIT",0)+decision_status_counts.get("EXPLICIT_NONE",0)
    learning=aggregate(outcomes)
    learning["source_counts"]=dict(Counter(x["source_type"] for x in outcomes))
    learning["outcome_file_count"]=len(outcomes)
    learning["canonical_decision_ids"]=[x["decision_id"] for x in outcomes]
    learning["identity_conflicts"]=conflicts
    learning["repeated_body_records"]=sum(x.get("repeated_body_identity_count",1)>1 for x in outcomes)
    learning["body_unavailable_records"]=sum(x.get("body_status")=="BODY_NOT_AVAILABLE" for x in outcomes)
    # Recent-day unique records and currently actual trades are independent.
    learning["current_day"]={"market_date":as_of,"decisions":latest_today,
                             "trades":[x for x in trade_rows if str(x.get("execution_date") or x.get("executed_at_beijing") or "")[:10]==as_of]}
    try:
        from historical_case_closure import receipt_digest
    except ModuleNotFoundError:
        from scripts.historical_case_closure import receipt_digest
    return {"status":"READY","mode":"EXPLICIT_RESEARCH_CONTRIBUTION_AND_OUTCOME_AUDIT","read_only":True,
        "historical_case_closure_sha256":receipt_digest(root),
        "market_date":as_of,"rule":"读取正式完成记录与旧正式事件的唯一归因；只统计显式research_evidence_used；后验按真实交易日成熟，不倒填历史证据。",
        "decision_attribution":{"total_decisions":total,"explicit_attribution_or_none":explicit,
            "explicit_coverage_ratio":round(explicit/total,4) if total else 0.0,"status_counts":dict(decision_status_counts),
            "mature_explicit_research_decisions":mature_explicit_decisions,"evidence_effectiveness":effectiveness,
            "effectiveness_interpretation":"方向调整收益只描述后验，不证明单一研究因果；多对象归因无明确绑定不计效果。"},
        "trade_attribution":{"total_trades":len(trade_rows),"attributed_trade_count":trade_counts["EXPLICIT"],
            "explicit_no_research_trade_count":trade_counts["EXPLICIT_NONE"],
            "legacy_or_unlinked_trade_count":len(trade_rows)-trade_counts["EXPLICIT"]-trade_counts["EXPLICIT_NONE"],
            "pit_link_rule":"成交归因消费唯一正式PIT resolver；不按最近正文猜测。"},
        "evidence_use_counts":dict(module_counts.most_common()),"recent_trades":trade_rows[:10],
        "decision_learning":learning,
        "outcome_files":{"path":"events/research/decision_outcomes/<decision_id>.json","schema_version":"2.0","maturity_horizons":list(HORIZONS)},
        "redundancy_review":{"automatic_deletion":False,"rule":"研究证据的实际贡献需独立核查，不自动删除或更新MASTER。",
            "mature_explicit_decision_count":mature_explicit_decisions,"sample_sufficient":mature_explicit_decisions>=20},
        "warnings":warnings[:20]}


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    print(json.dumps(build(root), ensure_ascii=False, indent=2))
