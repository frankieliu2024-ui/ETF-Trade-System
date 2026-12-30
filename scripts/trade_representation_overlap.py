"""Evidence-bound split/aggregate correction and ingress ambiguity guard.

Never infer duplicate executions merely from matching time and price. A
verified resolution binds the retired representation, original individual
fills and independent immutable broker statements; other ambiguous groups
must be resolved before a new economic event is created.
"""
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
import hashlib
import json

PATH = Path("events/reviews/trade-representation-closure-20261230-601899.json")
EXPERIENCE = Path("ETF交易复盘与经验库_2026.md")
ARCHIVE = Path("ETF市场行情档案_2026.md")
ID = "trade-representation-closure-20261230-601899"
NOTE = "已废止汇总凭证（不计入成交、现金流、费用或CASE）"

def load(p):
    return json.loads(Path(p).read_text(encoding="utf-8"))

def digest(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()

def read(root):
    p = Path(root)/PATH
    return load(p) if p.exists() else {}

def key(e):
    try:
        q, p = Decimal(str(e["quantity"])), Decimal(str(e["price"]))
        t = datetime.fromisoformat(str(e.get("executed_at_beijing") or e.get("executed_at") or e.get("trade_time_beijing") or e.get("trade_time") or ""))
        if t.tzinfo is None or not (q.is_finite() and p.is_finite() and q > 0 and p > 0):
            return None
        side = str(e.get("side") or "").upper()
        if side not in {"BUY","SELL"} or not e.get("code"):
            return None
        return (str(e["code"]),side,p,t,q)
    except (KeyError,ValueError,TypeError,InvalidOperation):
        return None

def active_events(root):
    return [load(p) for p in sorted((Path(root)/"events/trades").glob("*.json"))]

def _event(root,eid):
    if not eid or Path(eid).name != eid or eid in {".",".."}:
        raise ValueError("invalid trade event identity")
    e=load(Path(root)/"events/trades"/(eid+".json"))
    if e.get("event_id")!=eid:raise ValueError("event identity mismatch")
    return e

def _position(d,code):
    rows=[x for x in d.get("account_fact",{}).get("positions",[]) if x.get("code")==code]
    if len(rows)!=1:raise ValueError("missing unique broker position evidence")
    return int(rows[0]["quantity"])

def _statement_trades(d,code,identity):
    rows=d.get("trades") or d.get("trade_events") or [d.get("trade_event") or {}]
    return [x for x in rows if x.get("code")==code and key(x) and key(x)[:4]==identity[:4]]

def validate(root, receipt=None, *, before=False, check_documents=True):
    root=Path(root); r=receipt if receipt is not None else read(root)
    if not r:return {}
    if r.get("event_type")!="TRADE_REPRESENTATION_CLOSURE" or r.get("closure_id")!=ID:
        raise ValueError("invalid representation closure identity")
    e=_event(root,r["retired_event_id"]); originals=[_event(root,x) for x in r["component_event_ids"]]
    try:
        from historical_case_closure import identity_digest
    except ModuleNotFoundError:
        from scripts.historical_case_closure import identity_digest
    if len(originals)<2 or len({x["event_id"] for x in originals})!=len(originals):
        raise ValueError("distinct component fills required")
    historical={**e,"execution_status":"EXECUTED"}
    if identity_digest(historical)!=r["retired_original_identity_sha256"] or e.get("linked_decision_id"):
        raise ValueError("retired economics or attribution changed")
    if any(x.get("execution_status")!="EXECUTED" or identity_digest(x)!=r["component_identity_sha256"].get(x["event_id"]) for x in originals):
        raise ValueError("component trade mismatch")
    k=key(e); pieces=[key(x) for x in originals]
    if not k or any(x is None or x[:4]!=k[:4] for x in pieces) or sum(x[4] for x in pieces)!=k[4]:
        raise ValueError("representation not quantity-conserving")
    if Decimal(str(e["amount"]))!=sum(Decimal(str(x["amount"])) for x in originals) or Decimal(str(e["amount"]))!=k[2]*k[4]:
        raise ValueError("principal does not conserve")
    if any(e.get(f) is not None for f in ("fee","fee_amount")):
        raise ValueError("aggregate fee needs independent allocation")
    statements={}
    for s in r["evidence"]:
        p=(root/s["path"]).resolve()
        if not p.is_relative_to(root.resolve()) or not p.is_file() or digest(p)!=s["sha256"]:
            raise ValueError("broker evidence changed")
        statements[s["role"]]=load(p)
    if set(statements)!={"original_split","later_summary_1","later_summary_2","later_holding","exit_holding","opening_holding"}:
        raise ValueError("incomplete broker evidence")
    split=statements["original_split"]
    if sorted((x["event_id"],key(x)[4]) for x in _statement_trades(split,k[0],k))!=sorted((x["event_id"],key(x)[4]) for x in originals):
        raise ValueError("original split statement mismatch")
    for role in ("later_summary_1","later_summary_2"):
        rows=_statement_trades(statements[role],k[0],k)
        if len(rows)!=1 or key(rows[0])!=k:raise ValueError("later aggregate evidence mismatch")
    opening=_position(statements["opening_holding"],k[0])
    expected=opening+int(k[4])*(1 if k[1]=="BUY" else -1)
    for role in ("original_split","later_summary_1","later_summary_2","later_holding"):
        if _position(statements[role],k[0])!=expected:
            raise ValueError("broker position does not conserve")
    exit_event=_event(root,r["subsequent_exit_event_id"])
    if exit_event.get("execution_status")!="EXECUTED" or exit_event.get("code")!=k[0] or exit_event.get("side")!="SELL" or int(exit_event["quantity"])!=expected or _position(statements["exit_holding"],k[0])!=0:
        raise ValueError("subsequent full exit does not conserve")
    if before and e.get("execution_status")=="EXECUTED":
        if digest(root/"events/trades"/(e["event_id"]+".json"))!=r["retired_original_file_sha256"]:
            raise ValueError("original event changed")
    elif e.get("execution_status")!="SUPERSEDED" or e.get("superseded_by_event_ids")!=r["component_event_ids"] or e.get("representation_resolution_id")!=ID:
        raise ValueError("retirement not materialized")
    if not before and check_documents:
        text=(root/EXPERIENCE).read_text()
        if any(line.startswith("|20") and f"TRADE_EVENT:{e['event_id']} " in line for line in text.splitlines()) or NOTE not in text or ID not in text:
            raise ValueError("retired entry remains in active experience index")
        archive=(root/ARCHIVE).read_text()
        if not any(line.startswith(e["event_id"]+"｜") and NOTE in line for line in archive.splitlines()):
            raise ValueError("archive missing retired representation")
    return r

def apply(root, receipt):
    root=Path(root);r=validate(root,receipt,before=True)
    p=root/"events/trades"/(r["retired_event_id"]+".json")
    target=root/PATH
    if target.exists() and read(root)!=r:raise ValueError("immutable representation receipt conflict")
    e=load(p)
    if e["execution_status"]=="SUPERSEDED":
        validate(root,r);return r
    exp=root/EXPERIENCE;archive=root/ARCHIVE
    text=exp.read_text(); row=r["original_experience_row"]
    if text.splitlines().count(row)!=1:raise ValueError("original index row mismatch")
    note=f"- {NOTE}：{e['event_id']}；原汇总{e['quantity']}股、{e['amount']}元，已由 {'、'.join(r['component_event_ids'])} 完整表示。回执：{ID}。"
    text=text.replace(row+"\n","",1)
    heading="### 2.2 银证转账与非交易现金流水"
    if heading not in text:raise ValueError("missing experience section")
    text=text.replace(heading,note+"\n\n"+heading,1)
    raw=archive.read_text()
    lines=raw.splitlines()
    matches=[i for i,l in enumerate(lines) if l.startswith(e["event_id"]+"｜")]
    if len(matches)!=1:raise ValueError("missing unique archive line")
    lines[matches[0]]+=f" {NOTE}；回执：{ID}。"
    from state_manager import atomic_json_write
    from formal_file_mutation_gateway import write_formal_text_if_changed
    before={x:x.read_bytes() if x.exists() else None for x in (p,target,exp,archive)}
    try:
        e.update(execution_status="SUPERSEDED",superseded_by_event_ids=r["component_event_ids"],
                 supersession_reason="VERIFIED_SPLIT_AGGREGATE_OVERLAP",representation_resolution_id=ID,
                 execution_attribution={"status":"SUPERSEDED","replacement_event_ids":r["component_event_ids"]})
        atomic_json_write(p,e);atomic_json_write(target,r)
        write_formal_text_if_changed(root,exp.name,text)
        write_formal_text_if_changed(root,archive.name,"\n".join(lines)+("\n" if raw.endswith("\n") else ""))
        validate(root,r)
    except Exception:
        for f,b in before.items():
            if b is None:f.unlink(missing_ok=True)
            else:f.write_bytes(b)
        raise
    return r

def canonical_alias(root, trade, events=None):
    """A later matching aggregate may be ignored only under a validated receipt."""
    r=read(root)
    if not r:return ""
    retired=_event(root,r["retired_event_id"])
    same=key(trade) is not None and key(trade)==key(retired)
    if str(trade.get("event_id") or "")==retired["event_id"] and not same:
        raise ValueError("retired representation ID reused for different economics")
    if not same:return ""
    validate(root,r,check_documents=False)
    if events is not None:
        published={x.get("event_id"):x for x in events}
        try:
            from historical_case_closure import identity_digest
        except ModuleNotFoundError:
            from scripts.historical_case_closure import identity_digest
        retired_published=published.get(retired["event_id"],{})
        if (retired_published.get("execution_status")!="SUPERSEDED"
            or retired_published.get("superseded_by_event_ids")!=r["component_event_ids"]
            or identity_digest({**retired_published,"execution_status":"EXECUTED"})!=r["retired_original_identity_sha256"]
            or any(identity_digest(published.get(eid,{}))!=r["component_identity_sha256"][eid] for eid in r["component_event_ids"])):
            raise ValueError("published representation resolution incomplete")
    if trade.get("amount") is not None and Decimal(str(trade["amount"]))!=Decimal(str(retired["amount"])):
        raise ValueError("aggregate principal conflicts with verified receipt")
    if trade.get("broker_execution_id"):
        raise ValueError("new broker execution identifier requires independent reconciliation")
    if any(trade.get(f) is not None for f in ("fee","fee_amount")):
        raise ValueError("aggregate fee cannot be allocated to component fills without evidence")
    return retired["event_id"]

def ambiguity_groups(rows):
    """Find a possible aggregate of at least two different rows; no auto-dedup."""
    grouped={}
    for e in rows:
        k=key(e)
        if k:grouped.setdefault(k[:4],[]).append((k[4],str(e.get("event_id") or "")))
    issues=[]
    for group,items in grouped.items():
        for i,(qty,eid) in enumerate(items):
            sums={Decimal(0):0}
            for j,(q,_) in enumerate(items):
                if i==j or q>=qty:continue
                for total,n in list(sums.items()):
                    if total+q<=qty:sums[total+q]=max(sums.get(total+q,0),n+1)
                if len(sums)>10000:
                    issues.append((str(group),"partition search requires independent evidence"))
                    break
            if sums.get(qty,0)>=2:issues.append((str(group),eid))
    return issues

def filter_and_guard(root, trades):
    events=[x for x in active_events(root) if x.get("execution_status")=="EXECUTED"]
    remaining=[x for x in trades if not canonical_alias(root,x)]
    # Exact replay rows do not contribute another execution to the ambiguity test.
    seen={key(x) for x in events if key(x)}
    additions=[]
    prior_groups={k[:4] for e in events if (k:=key(e))}
    for x in remaining:
        k=key(x)
        if k and k not in seen:
            if k[:4] in prior_groups:
                raise ValueError("new quantity at existing execution time/price requires independent split/aggregate reconciliation: "+str(k))
            additions.append(x);seen.add(k)
    issues=ambiguity_groups(events+additions)
    if issues and additions:
        prior=set(ambiguity_groups(events))
        if set(issues)-prior:raise ValueError("ambiguous split/aggregate broker fills; independent statement/quantity reconciliation required: "+str(issues))
    return remaining
