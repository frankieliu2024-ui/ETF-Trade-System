"""Point-in-time research projections of immutable formal judgments.

The contribution-audit owner calls these read-only helpers. No business event,
trade, qualification or MASTER edit is created here.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median

try:
    from decision_trade_link import _completion_identity_and_time, _time, resolve_link
except ModuleNotFoundError:
    from scripts.decision_trade_link import _completion_identity_and_time, _time, resolve_link

HORIZONS = (1, 3, 5, 10)
CODE = re.compile(r"(?<!\d)(?:1[56]|5[0-9])\d{4}(?!\d|\s*(?:元|份|股|万元|亿元))")
SUFFIX = "__scheduled_review_completion.json"


def load(path):
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def learning_source_identity(audit):
    """Canonical digest of one published retrospective artifact."""
    if not isinstance(audit,dict) or not audit.get("market_date") or not audit.get("close_snapshot"):
        return ""
    return hashlib.sha256(json.dumps(audit,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def finite(value):
    try:
        x = float(value)
        return x if math.isfinite(x) and x > 0 else None
    except (ValueError, TypeError):
        return None


def body(event):
    return str(event.get("final_content") or (event.get("presentation_binding") or {}).get("full_content") or event.get("presentation_content") or event.get("FINAL_CONTENT") or "")


def production(event):
    fields = " ".join(str(event.get(k) or "") for k in ("source", "source_type", "environment", "event_id")).upper()
    return event.get("consumable_by_business_tasks") is not False and not re.search(r"(?:^|[^A-Z0-9])(?:NON_PRODUCTION|SYNTHETIC|FIXTURE|SIMULATION|TEST)(?:$|[^A-Z0-9])", fields)


def canonical_records(root):
    """Deduplicate exact completion aliases; do not collapse separate real runs."""
    records = {}
    aliases = {}
    ambiguous_aliases=set()
    conflicts = []
    def bind_alias(alias,key):
        alias=str(alias or "")
        if not alias or alias in ambiguous_aliases:return
        prior=aliases.get(alias)
        if prior and prior!=key:
            ambiguous_aliases.add(alias)
            aliases.pop(alias,None)
            conflicts.append("AMBIGUOUS_ALIAS:"+alias)
        else:
            aliases[alias]=key
    directory = root / "requests/live_snapshot"
    for path in sorted(directory.glob("*" + SUFFIX)):
        d = load(path)
        if not production(d) or not (
            d.get("report_type") == "ETF_FORMAL_DECISION" or
            (not d.get("report_type") and d.get("task_name") == "ETF正式决策")
        ):
            continue
        identity, when = _completion_identity_and_time(path, d)
        content = body(d)
        if not when:
            match = re.search(r"(20\d{6})[_-]?(\d{6})(?!\d)", path.name)
            if match:
                day,hms=match.groups()
                when=_time(f"{day[:4]}-{day[4:6]}-{day[6:]}T{hms[:2]}:{hms[2:4]}:{hms[4:]}+08:00")
        if not identity or not when:
            continue
        key = "FORMAL_COMPLETION:" + identity
        if key in records:
            if records[key]["content"] != content:
                conflicts.append(key)
            continue
        record = {"decision_id": key, "decision_time_beijing": when.isoformat(),
                  "market_date": when.date().isoformat(), "source_path": str(path.relative_to(root)),
                  "source_type": "FROZEN_COMPLETION", "event": d, "content": content,
                  "body_status": "AVAILABLE" if content else "BODY_NOT_AVAILABLE",
                  "content_hash": hashlib.sha256(content.encode()).hexdigest() if content else None}
        records[key] = record
        binding=d.get("presentation_binding") or {}
        for alias in (key, identity, d.get("decision_id"), d.get("report_id"), binding.get("report_id"), binding.get("request_id")):
            bind_alias(alias,key)
    # A mirror event explicitly pointing at the same completion is not another judgment.
    for directory in (root / "events/decisions", root / "events/reviews"):
        for path in sorted(directory.glob("*.json")):
            d = load(path)
            if not production(d) or d.get("event_type") not in {"FORMAL_DECISION", "FORMAL_DECISION_REPORT"}:
                # Historical structured test/legacy decision files omitted event_type.
                if directory.name != "decisions" or not d.get("formal_decision") or not production(d):
                    continue
            identity = str(d.get("decision_id") or path.stem)
            binding = d.get("presentation_binding") or {}
            source = Path(str(d.get("source_completion_path") or "")).name
            candidates = (identity, source.removesuffix(SUFFIX), binding.get("request_id"), d.get("request_id"), binding.get("report_id"))
            linked = next((aliases[str(x)] for x in candidates if x and str(x) in aliases), None)
            if linked:
                bind_alias(identity,linked)
                if body(d) and records[linked]["content"] and body(d) != records[linked]["content"]:
                    conflicts.append(linked)
                continue
            if identity in records:
                continue
            when = _time(d.get("decision_effective_at_beijing") or d.get("decision_time_beijing") or d.get("reviewed_at_beijing") or d.get("recorded_at_beijing"))
            day = when.date().isoformat() if when else str(d.get("market_date") or "")
            if not day:
                continue
            content = body(d)
            if not content and not isinstance(d.get("formal_decision"), dict):
                continue
            records[identity] = {"decision_id": identity, "decision_time_beijing": when.isoformat() if when else None,
                                 "market_date": day, "source_path": str(path.relative_to(root)),
                                 "source_type": "STRUCTURED_EVENT" if directory.name == "decisions" else "REPORT_EVENT",
                                 "event": d, "content": content, "content_hash": hashlib.sha256(content.encode()).hexdigest() if content else None}
            bind_alias(identity,identity)
    # Distinct recorded identities may reuse identical content. Preserve their
    # lineage but flag them; repeated same-day judgments are deduped in research.
    content_groups=defaultdict(list)
    for identity,record in records.items():
        if record["content_hash"]:
            content_groups[(record["market_date"],record["content_hash"])].append(identity)
    for identities in content_groups.values():
        if len(identities)>1:
            for identity in identities:records[identity]["repeated_body_identity_count"]=len(identities)
    for key in set(conflicts):
        if key in records:
            records[key]["identity_conflict"] = True
    return sorted(records.values(), key=lambda x: (x["market_date"], x["decision_time_beijing"] or "", x["decision_id"])), aliases, sorted(set(conflicts))


def execution_index(root, aliases):
    by_decision = defaultdict(list)
    all_trades = []
    for path in sorted((root / "events/trades").glob("*.json")):
        d = load(path)
        if not production(d) or str(d.get("execution_status") or "").upper() != "EXECUTED":
            continue
        linked, _, status = resolve_link(root, d, str(d.get("linked_decision_id") or ""))
        identity = aliases.get(linked, linked)
        row = {"event_id": d.get("event_id") or path.stem, "code": str(d.get("code") or ""),
               "name": d.get("name"), "side": d.get("side"), "quantity": d.get("quantity"),
               "price": d.get("price"), "amount": d.get("amount"),
               "executed_at_beijing": d.get("executed_at_beijing"), "confirmed_at_beijing": d.get("confirmed_at_beijing"),
               "execution_date": d.get("execution_date"), "linked_decision_id": identity or None, "pit_link_status": status}
        all_trades.append(row)
        if identity:
            by_decision[identity].append(row)
    return by_decision, all_trades


def sections(content):
    out = defaultdict(list)
    key = ""
    for line in content.replace("\\n", "\n").splitlines():
        match = re.match(r"^\s*【([^】]+)】", line)
        if match:
            key = match.group(1)
        elif line.strip():
            out[key].append(line.strip())
    return out


def action(text):
    """Recognize explicit object-local present judgments, not future conditions."""
    # Conditional tail cannot turn a present hold into an exit.
    text = re.split(r"若|如果|一旦|倘若|假如|未来|取消条件", text, maxsplit=1)[0]
    if re.search(r"(?:持仓数量|实际持有数量|持有数量|持仓|(?<!可用)(?<!可卖)(?<!可售)数量)(?:为|[:：])?0(?:份|股)?(?![\d.])", re.sub(r"\s+","",text)):
        return "NOT_HELD"
    if re.search(r"而非(?:并行)?新建Trial|不(?:并行)?新建Trial|不选择(?:新增|新建)|不作为新增表达",text):
        return "NO_DEPLOYMENT"
    if re.search(r"不(?:新建|建立|进入|建议|授予|执行|新增)(?:Trial|Confirm|买入)|不建Trial|不予(?:Trial|Confirm|部署)|(?:Trial|Confirm)(?:不成立|不授予|未通过)|(?:暂不|不宜|不支持)(?:买入|部署|新增|Trial|Confirm)|不进入机会|不新增资金|不部署|(?<![\d,.])0(?:\.00)?元", text):
        return "NO_DEPLOYMENT"
    if re.search(r"不(?:建议|需要|应|考虑|重复提出)?(?:全部)?退出|不(?:建议|需要)?(?:全部)?卖出|未触发(?:全部)?退出(?:条件|阈值)", text):
        return "HOLD" if "继续持有" in text else None
    if re.search(r"全部退出|全部卖出|清仓", text):
        return "EXIT"
    if re.search(r"新建\s*Trial|建议\s*Trial|进入\s*Trial并|Trial评估成立|直接\s*Confirm|Confirm升级|升级\s*Confirm|新增部署|建议买入|追加[0-9]", text) and not re.search(r"不(?:升级|进入)|未(?:达到|通过)|暂缓", text):
        return "BUY"
    if re.search(r"继续持有|继续\s*Trial|Trial继续|继续但不追加|继续Confirm|继续验证原对象", text):
        return "HOLD"
    if re.search(r"继续观察|保留观察|观察对象|观察候选|纳入观察|继续保留", text):
        return "OBSERVE"
    return None


def reason_tags(text):
    tags = []
    for tag, pattern in (
        ("THEME_OVERLAP", r"同主题|风险来源重叠|同一主要风险|边际价值|资本表达重叠"),
        ("PRICE_VOLUME", r"量价|成交承接|成交量|成交额|趋势|结构"),
        ("EXECUTION_CONSTRAINT", r"最小交易单位|最小单位|不可执行|金额档|向上取整"),
        ("FIXED_RISK", r"止损|止盈|风险阈值"),
        ("CASH_COMPETITION", r"胜过现金|弱于现金|现金优势|资金不足|可部署现金"),
        ("EVIDENCE_GAP", r"尚未确认|未回读|证据不足|缺失"),
    ):
        if re.search(pattern, text):
            tags.append(tag)
    return tags


def object_judgments(record, linked):
    """Collect actual object-level judgments; each object keeps source evidence."""
    found = defaultdict(list)
    content = record["content"]
    sect = sections(content)
    roles = {
        "全市场发现": "DISCOVERY", "Discovery候选": "DISCOVERY", "观察ETF": "OBSERVATION",
        "机会ETF": "OPPORTUNITY", "机会ETF逐只评估": "OPPORTUNITY", "全部实际持仓": "HOLDING",
        "当前正式判断": "DECISION", "最终管理动作": "FINAL_ACTION", "全市场机会与资本竞争": "CAPITAL",
    }
    for label, lines in sect.items():
        role = roles.get(label)
        if not role:
            continue
        for line in lines:
            # Split mixed groups at sentence/semicolon boundaries. A one-object
            # numbered line can bind its later clauses to that same object.
            codes = set(CODE.findall(line))
            if not codes:
                continue
            prefix = re.split(r"[：:]", line, maxsplit=1)[0]
            prefix_codes = set(CODE.findall(prefix))
            if role == "HOLDING" and len(prefix_codes)==1:
                codes = prefix_codes
            if len(codes) == 1:
                code = next(iter(codes))
                text = line
                result = action(text)
                found[code].append((role, result, text))
            else:
                for clause in re.split(r"[。；;]", line):
                    cs = set(CODE.findall(clause))
                    if not cs:
                        continue
                    result = action(clause)
                    # Shared group judgment needs an actual group action,
                    # not a comparison that mentions both alternative codes.
                    if len(cs)>1 and not re.search(r"^(?:\s*\d+[.)、]\s*)?继续持有|均(?:继续持有|不新增|不建Trial|未形成)|(?:全部|均)不(?:新建|新增)|[、，,]均(?:继续|不)", clause):
                        result = None
                    for code in cs:
                        found[code].append((role,result,clause))
    d = record["event"]
    summary=d.get("fact_summary")
    structured=summary.get("research_decision_objects") if isinstance(summary,dict) else None
    if isinstance(structured,list):
        for item in structured:
            if not isinstance(item,dict):continue
            primary=str(item.get("code") or "").strip()
            alternate=str(item.get("security_code") or "").strip()
            if primary and alternate and primary != alternate:
                continue  # conflicting identities are never silently reconciled
            code=primary or alternate;quote=str(item.get("source_text") or "");selected=item.get("action_class")
            if CODE.fullmatch(code) and quote and quote in content and set(CODE.findall(quote))=={code} and action(quote)==selected:
                found[code].append(("EXPLICIT_FROZEN_OBJECT",selected,quote))
    # Older canonical envelopes provide actual structured per-object rows;
    # use their explicit judgments even when the presentation is unavailable.
    for item in d.get("managed_position_reviews") or []:
        if not isinstance(item,dict):continue
        code=str(item.get("security_code") or item.get("code") or "")
        if not CODE.fullmatch(code):continue
        text="；".join(str(item.get(k) or "") for k in ("current_action","capital_destination","decisive_reason"))
        q=item.get("current_quantity")
        if q is not None and q in (0,0.0,"0"):
            selected="NOT_HELD"
        elif re.search(r"部分释放|减持|降低风险",str(item.get("current_action") or "")) and not re.search(r"全部退出|全部卖出",text):
            selected="HISTORICAL_PARTIAL_RELEASE"
        elif "持有管理" in text:
            selected="HOLD"
        else:
            selected=action(text)
        found[code].append(("HOLDING",selected,text))
    for item in d.get("etf_opportunity_reviews") or []:
        if not isinstance(item,dict):continue
        code=str(item.get("security_code") or item.get("code") or "")
        if not CODE.fullmatch(code):continue
        category=str(item.get("category") or "")
        role="OBSERVATION" if "OBSERV" in category else "OPPORTUNITY"
        text="；".join(str(item.get(k) or "") for k in ("conclusion","opportunity_status","reason"))
        selected=action(str(item.get("conclusion") or ""))
        if not selected and "无机会" in text:selected="OBSERVE" if role=="OBSERVATION" else "NO_DEPLOYMENT"
        found[code].append((role,selected,text))
    formal = d.get("formal_decision") or {}
    code = str(d.get("candidate_code") or formal.get("candidate_code") or "")
    if CODE.fullmatch(code):
        text = str(formal.get("amount_action") or formal.get("main_candidate") or "")
        found[code].append(("STRUCTURED", action(text), text))
    for trade in linked:
        if CODE.fullmatch(trade["code"]):
            found[trade["code"]].append(("EXECUTION", None, "已归因成交（独立于建议分类）"))
    # A report explicitly states zero new deployment across the whole node.
    # This permits an evaluation of candidate *non-deployment*, not a
    # fabricated object-specific rejection reason.
    decision_text = " ".join(sect.get("当前正式判断", []) + sect.get("最终管理动作", []))
    global_zero = bool(re.search(r"本节点不新增Trial或Confirm|本批次不新建Trial|本节点不新增(?:Trial|Confirm)|建议(?:新增)?部署\s*0元|均未形成新建Trial或Confirm|不新增Trial或Confirm", decision_text))
    out = []
    for code, entries in sorted(found.items()):
        roles_seen = sorted({r for r, _, _ in entries})
        chosen = None
        evidence = ""
        zero_rows = [t for r,a,t in entries if a=="NOT_HELD" and r in {"HOLDING","FINAL_ACTION","DECISION"}]
        if zero_rows:
            chosen,evidence="NOT_HELD",zero_rows[0]
        # Explicit final/action and holding statements outrank observation.
        for role in ("EXPLICIT_FROZEN_OBJECT","FINAL_ACTION","HOLDING","DECISION","OPPORTUNITY","CAPITAL","STRUCTURED","DISCOVERY","OBSERVATION"):
            if chosen == "NOT_HELD":
                break
            choices = [(a,t) for r,a,t in entries if r==role and a]
            if not choices:
                continue
            kinds = {a for a,t in choices}
            if len(kinds)>1:
                # "hold, no add" is a hold; contradictory BUY/EXIT are unknown.
                if kinds <= {"HOLD","NO_DEPLOYMENT","OBSERVE"} and "HOLD" in kinds:
                    choices = [(a,t) for a,t in choices if a=="HOLD"]
                else:
                    chosen = "CONFLICTING_JUDGMENT"; evidence = " | ".join(t[:350] for _,t in choices); break
            chosen,evidence = choices[0];break
        if "HOLDING" in roles_seen and chosen == "NO_DEPLOYMENT":
            # No add is not an exit or a holding judgment.
            holds = [t for r,a,t in entries if a=="HOLD"]
            chosen,evidence = ("HOLD",holds[0]) if holds else ("HOLDING_ACTION_UNCONFIRMED",evidence)
        if chosen=="BUY" and global_zero and "HOLDING" not in roles_seen:
            chosen="CONFLICTING_JUDGMENT"
        if chosen in (None,"OBSERVE") and global_zero and set(roles_seen)&{"DISCOVERY","OPPORTUNITY"} and "HOLDING" not in roles_seen:
            chosen = "NO_DEPLOYMENT_NODE_LEVEL";evidence = "本节点明确零新增；对象级原因以原文为准。"
        if chosen is None and roles_seen == ["OBSERVATION"]:
            chosen = "OBSERVE"
            evidence = entries[0][2]
        fills = [t for t in linked if t["code"]==code]
        tags = sorted(set(reason_tags(evidence)+[tag for r,a,t in entries if a==chosen for tag in reason_tags(t)]))
        out.append({"code":code,"roles":roles_seen,"action_class":chosen or "JUDGMENT_UNCONFIRMED",
                    "judgment_evidence":evidence[:500],"reason_tags":tags,
                    "execution_status":"CONFIRMED_LINKED_FILL" if fills else "NO_LINKED_FILL_RECORDED",
                    "linked_trade_ids":[t["event_id"] for t in fills]})
    return out


class MarketEvidence:
    """One bounded archive read per build, exact trading-date horizons."""
    def __init__(self, root, as_of):
        self.root = root
        self.as_of = as_of
        self.calendar = load(root/"config/market/a_share_trading_calendar_2026.json")
        self.closed = set(self.calendar.get("closed_dates") or [])
        self.by_day = defaultdict(list)
        self.close = defaultdict(dict)
        self.close_conflicts = set()
        self.discovery_by_snapshot = defaultdict(list)
        pulse = load(root/"data/state/discovery_pulse_index.json")
        for nodes in (pulse.get("days") or {}).values():
            if not isinstance(nodes,list):continue
            for node in nodes:
                if not isinstance(node,dict) or node.get("binding_status")!="BOUND_TO_SAME_A_SHARE_SNAPSHOT" or not node.get("identity"):continue
                if node.get("latest_snapshot") and node.get("source_snapshot_identity"):
                    self.discovery_by_snapshot[node["latest_snapshot"]].append(node)
        for p in sorted((root/"data/market/snapshots").glob("*.json")):
            d = load(p)
            day = str(d.get("market_date") or "")
            capture = _time(d.get("captured_at_beijing") or d.get("captured_at"))
            if not day or day>as_of or not capture or d.get("quality_status")!="PASS":
                continue
            rows = {}
            prior_prices = {}
            for r in d.get("rows") or []:
                code = str(r.get("symbol") or r.get("code") or "")
                if not CODE.fullmatch(code) or r.get("quality_status")!="PASS" or not finite(r.get("close")):
                    continue
                when = _time(r.get("effective_market_time_beijing") or r.get("as_of_beijing"))
                observed = _time(r.get("provider_observed_quote_time_beijing") or r.get("as_of_beijing")) or capture
                rows[code] = (float(r["close"]),when,observed)
                prior_prices[code] = finite(r.get("prev_close"))
            relative = str(p.relative_to(root))
            self.by_day[day].append((capture,relative,rows))
            if d.get("node") in {"close","1500"} and d.get("planned_time")=="15:00" and capture.date().isoformat()==day and capture.hour>=15:
                # Match canonical close contract, including all complete rows.
                if all(r.get("quality_status")=="PASS" and all(r.get(k) is not None for k in ("open","high","low","close","volume","amount")) for r in d.get("rows") or []):
                    for code,(price,when,observed) in rows.items():
                        self.add_close(day,code,{"price":price,"source":relative,"kind":"VERIFIED_SESSION_CLOSE","captured_at":capture.isoformat(),"prev_close":prior_prices.get(code)})
        for p in sorted((root/"data/market/discovery_history").glob("*.json")):
            day = p.stem
            if day>as_of: continue
            packet = load(p).get("broad_close_reference") or {}
            if packet.get("market_date")!=day or packet.get("source")!="TENCENT_QQ" or not packet.get("source_snapshot_digest") or packet.get("semantics")!="COMPLETED_SESSION_LIGHTWEIGHT_FEATURES_NOT_FULL_HISTORY_NOT_TRADE_QUOTE":
                continue
            for code,r in (packet.get("bars") or {}).items():
                if r.get("date")==day and r.get("_provider")=="tencent_qq_verified_close_reference" and str(r.get("effective_market_time_beijing") or "").startswith(day+"T15:00") and str(r.get("provider_observed_quote_time_beijing") or "").startswith(day+"T") and finite(r.get("close")):
                    self.add_close(day,code,{"price":float(r["close"]),"source":str(p.relative_to(root)),"kind":"VERIFIED_BROAD_CLOSE_REFERENCE","captured_at":packet.get("source_snapshot_as_of_beijing"),"prev_close":finite(r.get("prev_close"))})
    def add_close(self,day,code,row):
        old=self.close[day].get(code)
        if old and abs(old["price"]-row["price"])>max(0.00051,old["price"]*0.0001):
            self.close_conflicts.add((day,code))
        if not old:
            self.close[day][code]=row
    def valid_close(self, day, code):
        if (day,code) in self.close_conflicts:return None
        row=self.close.get(day,{}).get(code)
        if not row:return None
        previous=date.fromisoformat(day)-timedelta(days=1)
        while previous.weekday()>=5 or previous.isoformat() in self.closed:previous-=timedelta(days=1)
        old=self.close.get(previous.isoformat(),{}).get(code)
        # Do not let unexplained inconsistent economic prices enter learning.
        if old and (previous.isoformat(),code) not in self.close_conflicts and row.get("prev_close") and abs(old["price"]-row["prev_close"])>max(0.00051,old["price"]*0.0001):
            return None
        return row
    def targets(self, day):
        try: d=date.fromisoformat(day)
        except ValueError:return {}
        cap=self.calendar.get("coverage_end","")
        start=self.calendar.get("coverage_start","")
        if not cap or not start or day<start or day>cap:return {}
        result={}; n=0
        while n<max(HORIZONS):
            d+=timedelta(days=1)
            s=d.isoformat()
            if s>cap:break
            if d.weekday()<5 and s not in self.closed:
                n+=1
                if n in HORIZONS:result[n]=s
        return result

    def start(self,record):
        when=_time(record.get("decision_time_beijing"))
        if not when or record.get("identity_conflict"):return {},{},None
        e=record["event"];f=e.get("formal_decision") or {};b=e.get("fact_binding") or f.get("fact_binding") or {}
        explicit=b.get("snapshot_path") or b.get("latest_snapshot") or f.get("consumed_snapshot") or e.get("consumed_snapshot") or ""
        if isinstance(explicit,dict):explicit=explicit.get("path") or explicit.get("snapshot_path") or explicit.get("latest_snapshot") or ""
        explicit=str(explicit)
        day=when.date().isoformat()
        candidates=[]
        # Pre-open fallbacks are legal reference prices but not executions.
        prior=[x for x in self.by_day if x<day]
        days=[day]+([max(prior)] if prior and (when.hour<9 or (when.hour==9 and when.minute<30)) else [])
        if explicit:
            days=list(self.by_day)
        for d in days:
            for capture,path,rows in self.by_day.get(d,[]):
                if capture>when or (explicit and path!=explicit):continue
                if not explicit and d==day and (when-capture).total_seconds()>25*60:continue
                if not explicit and d!=day and "/snapshots/" in path and not any(x.get("source")==path for x in self.close.get(d,{}).values()):continue
                usable={c:p for c,(p,t,o) in rows.items() if t and t<=when and o<=when and (d==day or self.valid_close(d,c))}
                if usable:candidates.append((capture,path,usable))
        if not candidates:return {},{},None
        capture,path,prices=max(candidates,key=lambda x:x[0])
        proof={"status":"BOUND_SNAPSHOT_REFERENCE" if explicit else "LEGAL_PRE_DECISION_REFERENCE_NOT_PROOF_OF_CONSUMPTION",
               "source":path,"captured_at":capture.isoformat(),"cutoff":when.isoformat()}
        # Preserve object-local quote proof for off-pool candidates in the
        # exact archived Discovery pulse, not in a later current projection.
        extra={}
        for node in self.discovery_by_snapshot.get(path,[]):
            formed=_time(node.get("formed_at_beijing"))
            if not formed or formed>when:continue
            for c in node.get("candidates") or []:
                code=str(c.get("code") or "")
                spot=c.get("discovery_spot") or {};price=finite(spot.get("price"))
                q=spot.get("quote_time_evidence") or {}
                effective=_time(q.get("effective_market_time_beijing"))
                observed=_time(q.get("provider_observed_quote_time_beijing"))
                if not observed and isinstance(spot.get("provider_timestamp"),(int,float)):
                    try:observed=datetime.fromtimestamp(spot["provider_timestamp"]/1000,timezone.utc).astimezone(when.tzinfo)
                    except (OSError,ValueError,OverflowError):pass
                if not observed or observed>when or not price or code in prices:continue
                if q:
                    if q.get("status")!="DIRECTIONAL_ELIGIBLE" or not effective or effective>when:continue
                else:
                    # Old compact pulses retained timestamp only: accept a
                    # same-day continuous-session reference, never an execution.
                    effective=observed
                    minute=observed.hour*60+observed.minute
                    if observed.date()!=when.date() or not (570<=minute<=690 or 780<=minute<900) or (when-observed).total_seconds()>25*60:continue
                extra[code]={"price":price,"status":"ARCHIVED_DISCOVERY_SPOT_REFERENCE",
                  "source":"data/state/discovery_pulse_index.json","snapshot":path,"pulse_identity":node["identity"],
                  "formed_at":formed.isoformat(),"effective_at":effective.isoformat(),"observed_at":observed.isoformat(),"cutoff":when.isoformat()}
        proof["candidate_spot_proofs"]=extra
        return prices,proof,when

    def outcomes(self,record,objects):
        starts,proof,when=self.start(record)
        targets=self.targets(record["market_date"])
        for obj in objects:
            code=obj["code"]; p0=starts.get(code)
            spot=(proof.get("candidate_spot_proofs") or {}).get(code)
            obj["start_price"]=p0 or (spot or {}).get("price")
            obj["start_proof"]={k:v for k,v in proof.items() if k!="candidate_spot_proofs"} if p0 else spot or {"status":"START_PRICE_UNCONFIRMED"}
            p0=obj["start_price"]
            horizons={}
            for h in HORIZONS:
                target=targets.get(h)
                if not target:
                    horizons[f"T_plus_{h}"]={"status":"CALENDAR_UNCONFIRMED"};continue
                if target>self.as_of:
                    horizons[f"T_plus_{h}"]={"status":"PENDING","market_date":target};continue
                row=self.valid_close(target,code)
                if obj["action_class"]=="NOT_HELD":
                    horizons[f"T_plus_{h}"]={"status":"NOT_APPLICABLE","market_date":target};continue
                if not p0 or not row:
                    horizons[f"T_plus_{h}"]={"status":"DATA_MISSING","market_date":target,"reason":"START_PRICE_UNCONFIRMED" if not p0 else "TARGET_CLOSE_UNCONFIRMED_OR_CONFLICT"};continue
                ret=round((row["price"]/p0-1)*100,4)
                peers=[(r["price"]/starts[c]-1)*100 for c,r in self.close[target].items() if c in starts and c!=code and self.valid_close(target,c)]
                med=round(median(peers),4) if len(peers)>=3 else None
                a=obj["action_class"]
                direction=1 if a in {"BUY","HOLD"} else -1 if a in {"EXIT","NO_DEPLOYMENT","NO_DEPLOYMENT_NODE_LEVEL"} else None
                horizons[f"T_plus_{h}"]={"status":"MATURED","market_date":target,"close_proof":row,
                    "price_return_pct":ret,"paired_peer_median_pct":med,"paired_peer_count":len(peers),
                    "relative_to_paired_peers_pct_points":round(ret-med,4) if med is not None else None,
                    "direction_adjusted_cash_comparison_pct":round(ret*direction,4) if direction else None,
                    "missed_positive_price_return_pct":max(ret,0) if a in {"NO_DEPLOYMENT","NO_DEPLOYMENT_NODE_LEVEL"} else None}
            obj["horizons"]=horizons
        return objects


    def execution_outcomes(self, trade):
        price=finite(trade.get("price"));when=_time(trade.get("executed_at_beijing"))
        day=str(trade.get("execution_date") or "")[:10]
        if not when or when.date().isoformat()!=day or not price:return {"status":"EXECUTION_PRICE_OR_TIME_UNCONFIRMED"}
        results={}
        for h,target in self.targets(day).items():
            row=self.valid_close(target,trade["code"]) if target<=self.as_of else None
            results[f"T_plus_{h}"]={"market_date":target,"status":"PENDING" if target>self.as_of else "MATURED" if row else "DATA_MISSING"}
            if row:
                results[f"T_plus_{h}"].update({"post_fill_price_return_pct":round((row["price"]/price-1)*100,4),"close_proof":row})
        return {"status":"PRICE_ONLY","fill_price":price,"executed_at_beijing":when.isoformat(),"horizons":results,
                "boundary":"成交后的价格表现，不是手续费后实际盈亏；卖出后上涨或下跌只是后验。"}


def aggregate(outcomes):
    """Count decisions, then unique object/date/action observations (not pulses)."""
    raw=Counter(); cohorts=defaultdict(list); reason_cohorts=defaultdict(list); seen=set(); examples=[]
    for outcome in sorted(outcomes,key=lambda x:(x.get("decision_time_beijing") or "",x["decision_id"])):
        for obj in outcome.get("object_outcomes",[]):
            action=obj["action_class"];raw[action]+=1
            key=(outcome["market_date"],obj["code"],action)
            if key in seen:continue
            seen.add(key)
            for horizon,row in obj.get("horizons",{}).items():
                if row.get("status")!="MATURED":continue
                cohorts[(action,horizon)].append(row)
                if horizon in {"T_plus_5","T_plus_10"}:
                    for tag in obj.get("reason_tags") or []:reason_cohorts[(action,tag,horizon)].append(row)
                if horizon in {"T_plus_5","T_plus_10"} and row.get("missed_positive_price_return_pct",0) and row["missed_positive_price_return_pct"]>0:
                    examples.append({"decision_id":outcome["decision_id"],"decision_date":outcome["market_date"],"code":obj["code"],"horizon":horizon,"price_return_pct":row["price_return_pct"],"reason_tags":obj["reason_tags"],"source_path":outcome["source_path"]})
    rollup={}
    for (action,h),rows in sorted(cohorts.items()):
        vals=[r["price_return_pct"] for r in rows]
        compared=[r["direction_adjusted_cash_comparison_pct"] for r in rows if r["direction_adjusted_cash_comparison_pct"] is not None]
        rollup.setdefault(action,{})[h]={"observations":len(vals),"median_price_return_pct":round(median(vals),4),
           "positive_price_return_count":sum(v>0 for v in vals),"directional_positive_count":sum(v>0 for v in compared),"directional_observations":len(compared)}
    reasons=[]
    for (action,tag,h),rows in sorted(reason_cohorts.items()):
        vals=[r["price_return_pct"] for r in rows]
        reasons.append({"action_class":action,"reason_tag":tag,"horizon":h,"observations":len(vals),
                        "median_price_return_pct":round(median(vals),4),"positive_price_return_count":sum(v>0 for v in vals),
                        "interpretation":"EXPLORATORY_REVIEW_ONLY"})
    return {"raw_object_judgment_counts":dict(raw),"reason_cohorts":reasons,"unique_object_date_action_count":len(seen),"outcome_cohorts":rollup,
            "missed_upside_review_examples":sorted(examples,key=lambda x:-x["price_return_pct"])[:20],
            "method":"同日同对象同动作仅取首个判断作统计，所有原始判断仍归档；价格收益非实际策略收益，现金比较不含费用/利息，不将错失涨幅自动变成买入理由。"}
