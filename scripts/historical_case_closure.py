"""Canonical, evidence-bound historical CASE correction receipt.

This is a retrospective identity/disposition correction only. It cannot create
executions, change economics, reconstruct a formal decision, or change MASTER.
The existing formal-fact correction owner may materialize an explicitly
reviewed receipt; normal tasks only consume it.
"""
from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from datetime import datetime

RECEIPT_NAME="historical-case-closure-20261230"
RECEIPT_PATH=Path("events/reviews")/(RECEIPT_NAME+".json")
EXPERIENCE=Path("ETF交易复盘与经验库_2026.md")
CASE_PATTERN=re.compile(r"CASE-\d{8}-\d{2}")
EVENT_PATTERN=re.compile(r"<!--\s*TRADE_EVENT:([^\s>]+)\s*-->")
TERMINAL_PREFIX="CASE归属已核验不适用（历史归属结案）"
MAPPED={"VERIFIED_HISTORICAL_CASE","VERIFIED_FORMAL_EXECUTION_CASE"}
EXCLUDED={"NO_LINKED_FORMAL_DECISION","FORMAL_ACTION_CONFLICT","CONDITIONAL_ACTION_UNVERIFIED","SOURCE_REPRESENTATION_OVERLAP"}

def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))

def file_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def trade_identity(event):
    # Fees and later broker fee enrichment are intentionally independent.
    result={k:event.get(k) for k in ("event_id","code","side","quantity","price","amount","executed_at_beijing","execution_status")}
    result["execution_date"]=event.get("execution_date") or str(event.get("executed_at_beijing") or event.get("executed_at") or "")[:10]
    return result

def identity_digest(event):
    return hashlib.sha256(json.dumps(trade_identity(event),ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()

@lru_cache(maxsize=8)
def _receipt_cached(path,mtime,size):
    return _load(Path(path))

def read_receipt(root):
    path=Path(root)/RECEIPT_PATH
    if not path.is_file():
        return {}
    st=path.stat()
    return _receipt_cached(str(path),st.st_mtime_ns,st.st_size)

def receipt_digest(root):
    p=Path(root)/RECEIPT_PATH
    if not p.is_file():return ""
    original=file_digest(p)
    try:from trade_representation_overlap import PATH as resolution_path
    except ModuleNotFoundError:from scripts.trade_representation_overlap import PATH as resolution_path
    resolution=Path(root)/resolution_path
    # Preserve the original audit receipt; the learning source changes when
    # a separately reviewed economic retirement supersedes its overlap entry.
    return hashlib.sha256((original+":"+file_digest(resolution)).encode()).hexdigest() if resolution.is_file() else original

def learning_handoff_drift(root,current):
    digest=receipt_digest(root)
    if not digest or current.get("latest_valid_node") not in {"close","1500"}:
        return False
    try:audit=_load(Path(root)/"data/state/research_contribution_audit.json")
    except (OSError,ValueError):return False
    try:
        quality=_load(Path(root)/"data/state/execution_quality.json")
        context=_load(Path(root)/"data/state/decision_context.json")
    except (OSError,ValueError):quality={};context={}
    return bool(audit.get("close_snapshot")==current.get("latest_snapshot") and
                audit.get("market_date")==current.get("market_date") and
                (audit.get("historical_case_closure_sha256")!=digest or quality.get("historical_case_closure_sha256")!=digest
                 or (context.get("execution_quality") or {}).get("historical_case_closure_sha256")!=digest))

def _linked(e):
    return str(e.get("linked_decision_id") or "")

def _row_map(text):
    result={}
    for line in text.splitlines():
        if not line.startswith("|20"):continue
        m=EVENT_PATTERN.search(line)
        if not m:continue
        key=m[1]
        if key in result:raise ValueError("duplicate transaction marker "+key)
        result[key]=line
    return result

def projected_remark(item):
    allocations=item.get("case_allocations") or []
    note=[]
    if allocations:
        note=[x["case_id"] for x in allocations]
        note.append("历史CASE归属已核验")
        if len(allocations)>1:
            note.append("<!-- CASE_ALLOCATIONS:"+",".join(f"{x['case_id']}={x['allocation_quantity']}" for x in allocations)+" -->")
    else:
        note=[TERMINAL_PREFIX, item["reason"]]
    if item.get("effective_decision_id"):
        note.append("关联决策"+item["effective_decision_id"])
    note.extend(["真实成交已执行",f"历史核验回执:{RECEIPT_NAME}"])
    return "；".join(note)

def _evidence(root,item,cache):
    references=item.get("evidence") or []
    if not references:raise ValueError("missing independent evidence")
    for ref in references:
        rel=ref.get("path") or ""
        if not rel.startswith(("requests/","events/decisions/","events/trades/")):
            raise ValueError("invalid evidence path "+rel)
        p=(root/rel).resolve()
        if not p.is_relative_to(root.resolve()) or not p.is_file():
            raise ValueError("missing evidence "+rel)
        if rel not in cache:cache[rel]=file_digest(p)
        if cache[rel]!=ref.get("sha256"):
            raise ValueError("evidence changed "+rel)

def _matching_source_trade(root,item,event):
    """Original ingress must identify the event or exact economics and time."""
    refs=[r for r in item["evidence"] if r.get("kind")=="ORIGINAL_TRADE_INGRESS"]
    if len(refs)!=1:raise ValueError("expected one original trade ingress")
    source=_load(root/refs[0]["path"])
    target_time=str(event.get("executed_at_beijing") or event.get("executed_at") or "")[:19]
    def visit(obj):
        if isinstance(obj,dict):
            try:
                economic=(str(obj.get("code") or "")==event.get("code") and
                        str(obj.get("side") or obj.get("action") or "").upper()==event.get("side") and
                        int(obj.get("quantity"))==int(event["quantity"]) and
                        abs(float(obj.get("price"))-float(event["price"]))<1e-7)
            except (ValueError,TypeError):economic=False
            stamp=str(obj.get("executed_at_beijing") or obj.get("executed_at") or obj.get("trade_time") or "")[:19]
            if economic and (obj.get("event_id")==event.get("event_id") or (stamp and stamp==target_time)):
                return True
            return any(visit(v) for v in obj.values())
        if isinstance(obj,list):return any(visit(v) for v in obj)
        return False
    if not visit(source):raise ValueError("original ingress does not bind the exact trade")
    if item["disposition"]=="VERIFIED_HISTORICAL_CASE":
        owner=(source.get("projection_case_ownership") or {}).get(event["event_id"])
        if owner and [a["case_id"] for a in item["case_allocations"]]!=[owner]:
            raise ValueError("historical manifest CASE ownership conflicts")
    if item.get("allocation_basis"):
        basis=item["allocation_basis"]
        if len({b["trade_event_id"] for b in basis})!=len(basis):raise ValueError("repeated opening fill in basis")
        sums={}
        for b in basis:
            opening=_load(root/"events/trades"/(b["trade_event_id"]+".json"))
            if opening.get("execution_status")!="EXECUTED" or opening.get("code")!=event["code"] or opening.get("side")!="BUY" or int(opening["quantity"])!=int(b["quantity"]):
                raise ValueError("allocation opening trade mismatch")
            sums[b["case_id"]]=sums.get(b["case_id"],0)+int(b["quantity"])
        if sums!={a["case_id"]:int(a["allocation_quantity"]) for a in item["case_allocations"]}:
            raise ValueError("multi-CASE basis not quantity-conserving")

def _verify_decision(root,item,event):
    identity=item.get("effective_decision_id") or ""
    path=item.get("decision_source") or ""
    if not identity:
        if path:raise ValueError("unlinked record cannot assert decision source")
        return
    if not path:raise ValueError("missing decision source")
    p=root/path;d=_load(p)
    from decision_trade_link import _completion_identity_and_time,_effective_time,_time,completion_action_matches,_decision_mentions_trade
    if identity.startswith("FORMAL_COMPLETION:"):
        did,dt=_completion_identity_and_time(p,d)
        if identity!="FORMAL_COMPLETION:"+did:raise ValueError("decision identity mismatch")
        body=str(d.get("final_content") or "")
        excerpt=item.get("action_evidence") or ""
        if not excerpt or excerpt not in body:
            raise ValueError("missing exact frozen action evidence")
        if not completion_action_matches(body,event):
            raise ValueError("formal action does not match")
    else:
        dt=_effective_time(d)
        if str(d.get("decision_id") or p.stem)!=identity or not _decision_mentions_trade(d,event):
            raise ValueError("structured decision does not match")
    tt=_time(event.get("executed_at_beijing") or event.get("executed_at"))
    if not dt or not tt or dt>=tt:
        raise ValueError("decision must precede actual execution")
    if dt.date()!=tt.date():
        raise ValueError("historical closure expects proven same-day decision")

def validate(root,receipt=None,*,before_apply=False):
    """Validate all facts and evidence, before/after materialization."""
    root=Path(root)
    receipt=receipt if receipt is not None else read_receipt(root)
    if not receipt:return {},[]
    errors=[];items={};cache={}
    try:from trade_representation_overlap import validate as validate_resolution
    except ModuleNotFoundError:from scripts.trade_representation_overlap import validate as validate_resolution
    try:resolution=validate_resolution(root,check_documents=not before_apply)
    except Exception as exc:resolution={};errors.append("representation_resolution:"+str(exc))
    if receipt.get("event_type")!="HISTORICAL_CASE_ATTRIBUTION_CLOSURE" or receipt.get("audit_id")!=RECEIPT_NAME:
        return {},["receipt identity"]
    rows=receipt.get("items") or []
    if (len(rows)!=receipt.get("expected_count") or receipt.get("original_pending_count")!=83 or receipt.get("dependent_exit_count")!=1 or len(rows)!=84):
        return {},["receipt inventory count"]
    text=(root/EXPERIENCE).read_text(encoding="utf-8")
    try:table=_row_map(text)
    except ValueError as e:return {},[str(e)]
    for item in rows:
        eid=item.get("trade_event_id") or ""
        try:
            if not re.fullmatch(r"[A-Za-z0-9_.+-]+",eid) or eid in items:raise ValueError("duplicate/invalid identity")
            event=_load(root/"events/trades"/(eid+".json"))
            if eid==resolution.get("retired_event_id"):
                if item.get("disposition")!="SOURCE_REPRESENTATION_OVERLAP" or item.get("case_allocations") or identity_digest({**event,"execution_status":"EXECUTED"})!=item.get("economic_identity_sha256"):
                    raise ValueError("retired representation conflicts with prior CASE receipt")
                _evidence(root,item,cache)
                _matching_source_trade(root,item,event)
                items[eid]=item
                continue
            if event.get("event_id")!=eid or identity_digest(event)!=item.get("economic_identity_sha256"):
                raise ValueError("trade identity changed")
            if event.get("execution_status")!="EXECUTED":raise ValueError("not executed")
            if not str(item.get("reason") or "").strip():raise ValueError("missing reason")
            _evidence(root,item,cache)
            _matching_source_trade(root,item,event)
            status=item.get("disposition")
            allocations=item.get("case_allocations") or []
            if status not in MAPPED|EXCLUDED:raise ValueError("unrecognized terminal disposition")
            if bool(allocations)!=(status in MAPPED):raise ValueError("CASE eligibility/allocation conflict")
            if allocations:
                if len({x["case_id"] for x in allocations})!=len(allocations) or sum(int(x["allocation_quantity"]) for x in allocations)!=int(event["quantity"]) or any(int(x["allocation_quantity"])<=0 or not CASE_PATTERN.fullmatch(x["case_id"]) for x in allocations):
                    raise ValueError("allocation quantity/identity conflict")
                if not before_apply:
                    for a in allocations:
                        if not re.search(r"^### 2\.\d+ "+re.escape(a["case_id"])+r"[:：]",text,re.M):
                            raise ValueError("CASE heading not projected")
            if status=="VERIFIED_FORMAL_EXECUTION_CASE":
                if not item.get("effective_decision_id"):raise ValueError("formal CASE missing decision")
                _verify_decision(root,item,event)
            elif item.get("effective_decision_id"):
                raise ValueError("nonformal disposition cannot grant decision")
            row=table.get(eid) or ""
            cells=row.split("|")
            if len(cells)<11 or cells[3]!=str(event.get("code") or "") or {"买入":"BUY","卖出":"SELL"}.get(cells[4])!=event.get("side") or int(cells[5].replace(",",""))!=int(event["quantity"]) or abs(float(cells[6])-float(event["price"]))>0.00051:
                raise ValueError("transaction index economics mismatch")
            normalized_remark=re.sub(r"\[(CASE-\d{8}-\d{2})\]\(#case-\d{8}-\d{2}\)",r"\1",cells[10])
            if before_apply:
                # An idempotent retry must see either the exact original row
                # or the exact receipt projection, never a different claim.
                if cells[10]!=item.get("original_remark") and normalized_remark!=projected_remark(item):
                    raise ValueError("original transaction claim changed")
                if not (root/RECEIPT_PATH).exists() and file_digest(root/"events/trades"/(eid+".json"))!=item.get("original_event_sha256"):
                    raise ValueError("original trade version changed before commit")
                if _linked(event) not in {item.get("original_linked_decision_id") or "",item.get("effective_decision_id") or ""}:
                    raise ValueError("decision association changed")
            else:
                if normalized_remark!=projected_remark(item):raise ValueError("receipt/transaction projection mismatch")
                if _linked(event)!=(item.get("effective_decision_id") or ""):
                    raise ValueError("receipt/decision projection mismatch")
            items[eid]=item
        except Exception as exc:
            errors.append(f"{eid}:{exc}")
    return items,errors

def audited_item(root, event):
    """The receipt is the sole historical CASE authority; bind to the exact fill."""
    if not isinstance(event,dict):return None
    receipt=read_receipt(root)
    for item in receipt.get("items",[]):
        if item.get("trade_event_id")==event.get("event_id"):
            if event.get("execution_status")=="SUPERSEDED" and item.get("disposition")=="SOURCE_REPRESENTATION_OVERLAP":
                try:from trade_representation_overlap import validate as validate_resolution
                except ModuleNotFoundError:from scripts.trade_representation_overlap import validate as validate_resolution
                resolution=validate_resolution(root,check_documents=False)
                if resolution.get("retired_event_id")==event.get("event_id") and identity_digest({**event,"execution_status":"EXECUTED"})==item.get("economic_identity_sha256"):
                    return item
            if item.get("economic_identity_sha256")!=identity_digest(event) or _linked(event)!=(item.get("effective_decision_id") or ""):
                raise ValueError("historical audit identity changed: "+str(event.get("event_id")))
            return item
    return None

def _apply(root,receipt):
    """Materialize approved historical correction on the existing facts only."""
    root=Path(root)
    items,errors=validate(root,receipt,before_apply=True)
    if errors:raise ValueError("; ".join(errors))
    from formal_file_mutation_gateway import write_formal_text_if_changed
    from state_manager import atomic_json_write
    text=(root/EXPERIENCE).read_text(encoding="utf-8")
    rows=text.splitlines()
    for n,line in enumerate(rows):
        if not line.startswith("|20"):continue
        m=EVENT_PATTERN.search(line)
        if m and m[1] in items:
            fields=line.split("|")
            fields[10]=projected_remark(items[m[1]])
            # Canonical marker lives after the final column regardless of
            # historical in-cell TRADE_EVENT/CASE_ALLOCATIONS presentation.
            rows[n]="|".join(fields[:11])+f"| <!-- TRADE_EVENT:{m[1]} -->"
    text="\n".join(rows)+("\n" if text.endswith("\n") else "")
    # Append exact execution-only case descriptions; preserve existing headings
    # and add a single event detail line for each verified allocation.
    end="<!-- AUTO_CASE_DETAILS_END -->"
    for case in receipt.get("new_case_sections") or []:
        if not re.search(r"^### 2\.\d+ "+re.escape(case["case_id"])+r"[:：]",text,re.M):
            text=text.replace(end,case["markdown"].rstrip()+"\n"+end,1)
    for eid,item in items.items():
        for allocation in item.get("case_allocations") or []:
            cid=allocation["case_id"]
            start=re.search(r"^### 2\.\d+ "+re.escape(cid)+r"[:：][^\n]*",text,re.M)
            if not start:raise ValueError("missing CASE heading "+cid)
            stop=re.search(r"^### |^<!-- AUTO_CASE_DETAILS_END -->",text[start.end():],re.M)
            boundary=start.end()+stop.start() if stop else len(text)
            section=text[start.start():boundary]
            tag=f"历史归属核验 {RECEIPT_NAME}｜{eid}｜{allocation['allocation_quantity']}"
            if tag not in section:
                text=text[:boundary].rstrip()+"\n- "+tag+"；真实成交归属，不补造当时判断或后验评价。\n"+text[boundary:]
    # Only attribution metadata is mutable. Existing amount, quantity, price,
    # fees, execution status, confirmation time and identity are untouched.
    for eid,item in items.items():
        p=root/"events/trades"/(eid+".json");event=_load(p)
        if event.get("execution_status")=="SUPERSEDED":continue
        link=item.get("effective_decision_id") or ""
        if _linked(event)!=link:
            event["linked_decision_id"]=link or None
            event["execution_attribution"]={
                "status":"READY" if link else "NO_LINKED_DECISION",
                "decision_id":link or None,
                "resolution":"HISTORICAL_CASE_AUDITED_EXPLICIT" if link else "HISTORICAL_CASE_AUDITED_NON_FORMAL",
                "historical_case_audit":RECEIPT_NAME,
            }
            # An old hypothesis linked to a different decision is not evidence.
            if event.get("hypothesis_id"):event["hypothesis_id"]=None
            assert identity_digest(event)==item["economic_identity_sha256"]
            atomic_json_write(p,event)
    path=root/RECEIPT_PATH
    if path.exists() and _load(path)!=receipt:raise ValueError("immutable historical receipt conflict")
    if not path.exists():atomic_json_write(path,receipt)
    write_formal_text_if_changed(root,EXPERIENCE.name,text)
    _,errors=validate(root,receipt)
    if errors:raise ValueError("; ".join(errors))
    return {"count":len(items),"dispositions":{s:sum(1 for x in items.values() if x["disposition"]==s) for s in sorted(MAPPED|EXCLUDED)}}

def apply(root,receipt):
    """Prepare the reviewed changes in isolation; roll back if validation fails."""
    root=Path(root)
    files=[root/EXPERIENCE,root/RECEIPT_PATH]
    for item in receipt.get("items",[]):
        event_id=item.get("trade_event_id") or ""
        if not re.fullmatch(r"[A-Za-z0-9_.+-]+",event_id):raise ValueError("invalid event identity")
        files.append(root/"events/trades"/(event_id+".json"))
    before={p:p.read_bytes() if p.exists() else None for p in files}
    try:
        return _apply(root,receipt)
    except Exception:
        for p,raw in before.items():
            if raw is None:
                if p.exists():p.unlink()
            elif not p.exists() or p.read_bytes()!=raw:
                temp=p.with_suffix(p.suffix+".rollback")
                temp.write_bytes(raw);temp.replace(p)
        raise

def exact_prior_case_owner(root,event,text):
    """Return one still-open quantity-proven owner, not the most recent code."""
    from formal_document_structure import case_ownership_excludes_auto_mapping
    from decision_trade_link import _time
    cutoff=_time(event.get("executed_at_beijing") or event.get("executed_at"))
    if not cutoff:return ""
    side=str(event.get("side") or "").upper()
    if side!="SELL" and not (side=="BUY" and str(event.get("lifecycle") or "").upper()=="CONFIRM"):
        return ""
    indexed=_row_map(text);net={};unassigned=0
    for p in (Path(root)/"events/trades").glob("*.json"):
        prior=_load(p)
        if prior.get("event_id")==event.get("event_id") or prior.get("execution_status")!="EXECUTED" or prior.get("code")!=event.get("code"):continue
        when=_time(prior.get("executed_at_beijing") or prior.get("executed_at"))
        if not when or when>=cutoff:continue
        quantity=int(prior.get("quantity") or 0)
        sign=1 if str(prior.get("side")).upper()=="BUY" else -1
        row=indexed.get(prior["event_id"],"")
        if not row or case_ownership_excludes_auto_mapping(row):
            unassigned+=sign*quantity;continue
        remark=row.split("|")[10]
        ids=sorted(set(CASE_PATTERN.findall(remark)))
        marker=re.search(r"<!--\s*CASE_ALLOCATIONS:([^>]+)\s*-->",remark)
        if marker:
            pairs=[(k,int(v)) for k,v in re.findall(r"(CASE-\d{8}-\d{2})=(\d+)",marker[1])]
            if len(pairs)!=len(ids) or sum(v for _,v in pairs)!=quantity:
                return ""
        elif len(ids)==1:pairs=[(ids[0],quantity)]
        else:
            unassigned+=sign*quantity;continue
        for cid,qty in pairs:net[cid]=net.get(cid,0)+sign*qty
    if unassigned or any(x<0 for x in net.values()):return ""
    opened=[(cid,q) for cid,q in net.items() if q>0]
    if len(opened)!=1:return ""
    cid,qty=opened[0]
    if side=="SELL" and int(event.get("quantity") or 0)>qty:return ""
    return cid
